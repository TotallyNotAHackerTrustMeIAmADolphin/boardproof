"""Bring the library symbols embedded in a sheet up to date with the library (GitHub issue 115, tool ``refresh_lib_symbols``).

The gap, measured with kicad-cli 10 on a project library changed through the write layer
(docs/ARCHITECTURE.md, known facts):

- the copy of a library symbol that a sheet embeds in ``lib_symbols`` stays as it was when the library
  symbol changes; ``add_symbols`` reads the sheet's embedded copy for a ``lib_id`` it already holds
  (``seed_symbol_defs`` skips a cached one), so a symbol placed afterwards gets the OLD pin layout;
- KiCad's ERC reports one ``lib_symbol_mismatch`` warning per placed symbol whose embedded copy differs
  from the library.

``refresh_lib_symbols`` replaces the embedded copy of each STALE chosen ``lib_id`` by the library's current
symbol, the one ``add_symbols`` would embed (``sheet_editing._load_library_entry``). Stale means: kicad-cli's ERC
names a placed symbol of it in a ``lib_symbol_mismatch`` finding, or its pin census differs from the library's, or
the two differ in anything else the sheet draws or connects from the copy (issue 581: ERC says nothing about the
visibility of pin numbers and names, a pin's length, shape and hidden state, text sizes, graphic texts, alternate pin
functions or the jumper flag; measured). For the comparison KiCad brings both into one form: ``kicad-cli sym upgrade
--force`` rewrites scratch libraries, the embedded copy read with the sheet's file version and the raw library symbol with
the library's (KiCad reads the same text differently in another version). The results are compared node by node, whatever
the node is; only the nodes in ``_PLACED_SYMBOL_HAS_ITS_OWN`` and the place and look of library fields do not count, and
a difference there is listed. A copy that cannot be compared is listed as ``undecided``, never as unchanged.
The text of the files is never compared: a sheet KiCad wrote embeds copies in KiCad's newer format (``in_pos_files``,
``duplicate_pin_numbers_are_jumpers``, ``show_name``, an empty pin name), the library file of the pic_programmer
demo is older, and the two differ as text while KiCad sees no mismatch (measured). The copy this tool writes has
the text of the library file, like the one ``add_symbols`` writes, with body styles and empty texts written out
(``symbol_version.said_outright``), if KiCad reads it in this sheet as it reads the library;
else KiCad's current form of the symbol, if that holds for it; else nothing is written for it and it is ``undecided``. Nothing else is touched: placed symbols, their instance data, wires and labels keep their bytes. It runs on the pipeline of
every sheet writer (``sheet_editing.run``: lock check, staged check, kicad-cli netlist and ERC of scratch
copies before and after, write layer with reload verify, ``dry_run``).

What it refuses, and what it reports:

- a placed pin number the new symbol no longer has (``pins_removed``, listed per symbol, no override: the
  placed symbol would carry a pin that does not exist), and a placed unit the new symbol lacks
  (``unit_missing``);
- a netlist that changes (``connectivity_changed``: a wired pin that moved, a new pin on a wire end,
  a new unconnected pin) unless ``allow_connectivity_change``;
- an ERC census with MORE violations of any type than before (``erc_changed``) unless
  ``allow_connectivity_change``; fewer is the point (the ``lib_symbol_mismatch`` warnings go) and is listed;
- a loaded library symbol whose pins differ from the library file read raw, and a refreshed copy that would not read in the
  sheet as the library symbol does in its file (``write_not_verified``).

Pins that moved, were renamed or retyped, and pins the new symbol adds, are listed per symbol.

A placed symbol with a ``lib_name`` uses an embedded copy of another name (a variant: KiCad keeps one when the
symbol on the sheet differs from the copy of its ``lib_id``, which can be an edit someone made on the sheet). A
``lib_id`` named in ``lib_ids`` addresses every placed symbol of it, so its variants are refreshed too, each in
place under its own name (the placed symbols keep their bytes). Without ``lib_ids`` variants are left alone and listed
with what differs. A copy that placed symbols of several ``lib_id``s share has no single library symbol to follow: it
is undecided, and refused when named. A placed symbol whose copy the sheet does not embed is undecided too.
"""

from __future__ import annotations

import copy
import tempfile
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import kicad_cli, project_check, sheet_authoring, symbol_derive, symbol_libs, symbol_version, title_block, write_layer
from boardproof import sheet_editing as se
from boardproof.sheet_authoring import SheetAuthoringError, why_of
from boardproof.sheet_tree import property_parts

MAX_LISTED = se.MAX_LISTED

# Nodes of the embedded copy whose value is neither drawn nor connected, because the placed symbol carries its own (measured:
# SVG and nets stay equal). Every other node counts as a difference, a token nobody has seen yet included. The place and look
# of a library field belongs here too, its text does not: a graphic text such as ${SYMBOL_KEYWORDS} draws it and the netlist
# lists it. A symbol whose graphics hold such a ${..} has no exempt node at all (see ``_differences``).
_PLACED_SYMBOL_HAS_ITS_OWN = frozenset({
    "in_bom",  # the bill of materials reads the placed symbol's own flag
    "on_board",  # the netlist reads the placed symbol's own flag
    "in_pos_files",  # the placed symbol has its own flag; it only concerns position files
    "exclude_from_sim",  # the simulator reads the placed symbol's own flag
})


def _check_lib_ids(lib_ids: Any) -> list[str] | None:
    if lib_ids is None:
        return None
    if not isinstance(lib_ids, list) or not lib_ids:
        raise SheetAuthoringError("invalid_spec", "lib_ids must be a non-empty list of Library:Symbol names, or omitted for every library symbol the sheet embeds")
    for lib_id in lib_ids:
        if not isinstance(lib_id, str) or not lib_id.strip() or lib_id != lib_id.strip() or any(c in lib_id for c in "\r\n\t  "):
            raise SheetAuthoringError("invalid_spec", f"lib_ids holds {lib_id!r}: each must be a non-empty one-line Library:Symbol name without edge whitespace")
        nick, _, name = lib_id.partition(":")
        if not nick or not name:
            raise SheetAuthoringError("invalid_spec", f"lib_ids holds {lib_id!r}, which has no Library:Symbol form")
    if len(set(lib_ids)) != len(lib_ids):
        raise SheetAuthoringError("invalid_spec", "lib_ids names the same library symbol twice")
    return list(lib_ids)


def _pin_census(symbol: SExp) -> Counter:
    """Every pin of a library symbol (all its units and body styles) as (unit, style, number, name, type, x, y, angle),
    read from the raw nodes."""
    census: Counter = Counter()
    for sub in se._kids(symbol, "symbol"):
        parts = (sub.get_string(0) or "").rsplit("_", 2)
        unit, style = (parts[1], parts[2]) if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit() else ("?", "?")
        for pin in se._kids(sub, "pin"):
            at = pin.find_children("at")
            name, number = pin.find_children("name"), pin.find_children("number")
            census[(
                unit, style, (number[0].get_string(0) if number else "") or "~", (name[0].get_string(0) if name else "") or "~",
                str(pin.children[0].value) if pin.children and pin.children[0].is_atom else "",
                round(at[0].get_float(0), 4) if at else None, round(at[0].get_float(1), 4) if at else None,
                round(at[0].get_float(2), 4) if at and len(at[0].children) > 2 else 0.0,
            )] += 1
    return census


def _library_file(sheet_path: Path, lib_id: str) -> Path | None:
    nick = lib_id.split(":", 1)[0]
    resolution = symbol_libs.resolve_symbol_libraries(sheet_path, [lib_id])
    if nick in resolution.files:
        return resolution.files[nick]
    for folder in symbol_libs.kicad_symbol_dirs():
        if (folder / f"{nick}.kicad_sym").is_file():
            return folder / f"{nick}.kicad_sym"
    return None


def _raw_library_symbol(sheet_path: Path, lib_id: str) -> SExp:
    """The library symbol read raw from its file."""
    file = _library_file(sheet_path, lib_id)
    if file is None:
        raise SheetAuthoringError("write_not_verified", f"check embedded_pins_equal_library: the library file of {lib_id!r} cannot be found again; nothing was written", check="embedded_pins_equal_library")
    root = write_layer.load(file)
    name = lib_id.split(":", 1)[1]
    found = [s for s in se._kids(root, "symbol") if s.get_string(0) == name]
    if len(found) != 1:
        raise SheetAuthoringError("write_not_verified", f"check embedded_pins_equal_library: the library file has {len(found)} symbols named {name!r}; nothing was written", check="embedded_pins_equal_library")
    return found[0]


def _raw_library_census(sheet_path: Path, lib_id: str) -> Counter | None:
    """The pins of the library symbol read raw from its file; None when the symbol extends another (the embedded copy is
    flattened, so the two are not comparable pin for pin here)."""
    symbol = _raw_library_symbol(sheet_path, lib_id)
    return None if symbol_libs.parent_of(symbol) else _pin_census(symbol)


def _file_version(root: SExp) -> int | None:
    found = root.find_children("version")
    return found[0].get_int(0) if found else None


def _renamed(entry: SExp, name: str) -> SExp:
    """A copy of a library symbol under another name, its drawing blocks named ``<name>_<unit>_<style>`` as KiCad needs them."""
    out = copy.deepcopy(entry)
    write_layer.set_string(out, 0, name)
    for sub in se._kids(out, "symbol"):
        write_layer.set_string(sub, 0, "_".join([name.split(":", 1)[-1], *(sub.get_string(0) or "").rsplit("_", 2)[1:]]))
    return out


def _library_tree(symbols: list[SExp], version: int) -> SExp:
    return SExp.list("kicad_symbol_lib", SExp.list("version", version), SExp.list("generator", write_layer.string("boardproof")), *symbols)


def _upgraded(symbols: list[SExp], version: int) -> SExp | str:
    """The library of ``symbols`` as this kicad-cli writes it, or why KiCad does not take it. Raises ``KicadCliError``
    when kicad-cli cannot run."""
    try:
        return write_layer.rewritten(_library_tree(symbols, version), "compare.kicad_sym")
    except write_layer.WriteLayerError as exc:
        if "exit_code" in exc.details:  # KiCad read the library and refused it
            return str(exc)
        raise kicad_cli.KicadCliError(str(exc)) from exc


@lru_cache(maxsize=4)
def _newest_library_version(cli: str) -> int:
    """The symbol library version kicad-cli ``cli`` writes; it refuses a newer one (a sheet's own version can be higher)."""
    root = _upgraded([], 20211014)
    version = None if isinstance(root, str) else _file_version(root)
    if version is None:
        raise kicad_cli.KicadCliError(f"{cli} does not write a symbol library with a version")
    return version


def _in_kicads_form(symbols: list[SExp], version: int | None) -> list[SExp | str]:
    """Each library symbol as KiCad reads it in a file of ``version`` and writes it today; a text says why one could not be had."""
    if version is None:
        return ["the file has no version KiCad would read it with"] * len(symbols)
    names = [f"S{i}" for i in range(len(symbols))]
    version = min(version, _newest_library_version(str(kicad_cli.find_kicad_cli())))
    renamed = [_renamed(symbol, name) for symbol, name in zip(symbols, names, strict=True)]
    root = _upgraded(renamed, version)
    if isinstance(root, str):  # one symbol KiCad does not take fails the whole library
        return [root] if len(symbols) == 1 else [_in_kicads_form([symbol], version)[0] for symbol in symbols]
    found = {s.get_string(0): s for s in se._kids(root, "symbol")}
    return [found.get(name, "KiCad dropped the symbol when it rewrote the library") for name in names]


def _items(symbol: SExp) -> Counter:
    """Every node of a library symbol in KiCad's form as (it counts, what it is, its text). The order is not kept: KiCad
    sorts the nodes itself (measured, two overlapping filled bodies swapped give the same SVG)."""
    items: Counter = Counter()
    for node in symbol.children[1:]:
        text = write_layer.serialise(node, compact=True)
        if node.is_atom:
            items[(True, text, text)] += 1
        elif node.name == "symbol":
            unit, style = (node.get_string(0) or "").rsplit("_", 2)[1:]
            where = f"unit {unit} style {style}"
            items[(True, where, "")] += 1
            for child in node.children[1:]:
                number = se._kids(child, "number") if not child.is_atom and child.name == "pin" else []
                what = f"pin {number[0].get_string(0)}" if number else str(child.value) if child.is_atom else child.name
                items[(True, f"{what} ({where})", write_layer.serialise(child, compact=True))] += 1
        elif node.name == "property":
            key, value, private = property_parts(node)
            items[(True, f"field {key}", f"{private} {value}")] += 1
            items[(False, f"field {key} (place or look)", " ".join(write_layer.serialise(c, compact=True) for c in node.children if not c.is_atom))] += 1
        else:
            items[(node.name not in _PLACED_SYMBOL_HAS_ITS_OWN, node.name, text)] += 1
    return items


def _differences(old: SExp, new: SExp) -> tuple[list[str], list[str]]:
    """What differs between two library symbols in KiCad's form: what counts, and what the placed symbol carries itself."""
    a, b = _items(old), _items(new)
    odd = [*(a - b), *(b - a)]
    variables = any("${" in write_layer.serialise(sub, compact=True) for symbol in (old, new) for sub in se._kids(symbol, "symbol"))
    return sorted({what for counts, what, _ in odd if counts or variables}), sorted({what for counts, what, _ in odd if not (counts or variables)})


def _listed(items: list) -> list:
    """At most ``MAX_LISTED`` items, the cut said."""
    return items if len(items) <= MAX_LISTED else [*items[:MAX_LISTED], f"... and {len(items) - MAX_LISTED} more"]


def _load(path: Path, lib_id: str, explicit: bool) -> tuple[SExp | None, str | None]:
    """The library's current embeddable node of ``lib_id`` and no reason, or None and why it cannot be had (an explicit
    request refuses instead)."""
    try:
        nodes = se._load_library_entry(path, lib_id)
    except symbol_derive._Refused:  # it extends another and cannot be flattened: its raw node stands in, and the comparison with the library says why it is undecided
        return _renamed(_raw_library_symbol(path, lib_id), lib_id), None
    except SheetAuthoringError as exc:
        if explicit:
            raise
        return None, why_of(exc)  # a skipped row of a call that may write (issue 834)
    entry = [n for n in nodes if n.get_string(0) == lib_id]
    if len(entry) != 1 or len(nodes) != 1:
        reason = f"the library holds {len(entry)} symbol(s) named {lib_id!r} and {len(nodes)} to embed"
        if explicit:
            raise SheetAuthoringError("lib_unresolved", f"{lib_id}: {reason}; nothing was written", lib_id=lib_id)
        return None, reason
    return entry[0], None


def _pin_row(pin: dict) -> dict:
    return {"pin": pin["number"], "name": pin["name"], "type": pin.get("type", ""), "at": [pin["x"], pin["y"]]}


def _erc(sheet: se.Sheet, sheet_file: Path, replacement: SExp | None) -> tuple[Counter, list[str], set[str]]:
    """kicad-cli's ERC census of the project from a scratch copy that also holds the project-local symbol libraries (without
    them ERC cannot compare an embedded copy with its library and shows no lib_symbol_mismatch: measured), with
    ``replacement`` in the place of this sheet. Returns the census, what could not be copied and the uuids kicad-cli names in its lib_symbol_mismatch findings."""
    tree = sheet.tree
    with tempfile.TemporaryDirectory(prefix="boardproof-refresh-erc-") as tmp:
        scratch = Path(tmp) / "p"
        copied = sheet_authoring._copy_project(tree, [], scratch)
        problems = project_check._copy_project_libraries(tree.project_dir, scratch)
        if replacement is not None:
            sheet_authoring._save_in_copy(tree, scratch, sheet_file.resolve(), replacement)
        from boardproof import kicad_cli

        report = kicad_cli.run_erc(copied)
        census: Counter = Counter()
        stale: set[str] = set()
        for sh in report.get("sheets", []):
            for v in sh.get("violations", []):
                census[(v.get("type", "?"), v.get("severity", "?"))] += 1
                if v.get("type") == "lib_symbol_mismatch":
                    stale |= {str(i["uuid"]) for i in v.get("items", []) if i.get("uuid")}
        return census, problems, stale


def _sources(entries: list[SExp], placed: list[SExp]) -> dict[str, list[str]]:
    """Per embedded copy the ``lib_id``s it stands for: those of the placed symbols that use it, else its own name."""
    users: dict[str, set[str]] = {}
    for node in placed:
        users.setdefault(se._lib_name_of(node), set()).add(node.find_children("lib_id")[0].get_string(0) or "")
    names = [e.get_string(0) or "" for e in entries]
    return {n: sorted(users[n]) if n in users else [n] if ":" in n else [] for n in names}


def _alternates_lost(node: SExp, entry: SExp) -> list[dict]:
    """The alternate pin functions chosen on the placed symbol that the library symbol does not offer for that pin number."""
    offered = {(number.get_string(0), alternate.get_string(0)) for sub in se._kids(entry, "symbol") for pin in se._kids(sub, "pin")
               for number in se._kids(pin, "number") for alternate in se._kids(pin, "alternate")}
    chosen = [(pin.get_string(0), alternate.get_string(0)) for pin in se._kids(node, "pin") for alternate in se._kids(pin, "alternate")]
    return [{"pin": number, "alternate": name} for number, name in chosen if (number, name) not in offered]


def flattened_text(root: SExp, lib_id: str) -> SExp:
    """The library symbol ``lib_id`` that extends another, flattened from the text of its library ``root`` as it stands. What KiCad
    makes of it in a sheet is NOT proven here (``embeddable`` does that). Raises ``symbol_derive._Refused``."""
    name = lib_id.split(":", 1)[1]
    chain = symbol_derive._chain(root, name, lib_id)
    for symbol in chain:
        se._require_unit_block_names(symbol, lib_id)
    return _renamed(symbol_derive._flattened(chain, name, lib_id), lib_id)


def _flattened_as_kicad(root: SExp, lib_ids: list[str]) -> dict[str, SExp | str]:
    """Each library symbol of ``lib_ids`` that extends another, from its library's ``root``: KiCad rewrites it with the symbols it
    extends (one run for all), then ``symbol_derive`` flattens them like KiCad's ``LIB_SYMBOL::Flatten``. A text says why one cannot be had."""
    version = _file_version(root)
    if version is None:
        return dict.fromkeys(lib_ids, "the library file has no version KiCad would read it with")
    out: dict[str, SExp | str] = {}
    chains: dict[str, list[SExp]] = {}
    for lib_id in lib_ids:
        try:
            chains[lib_id] = symbol_derive._chain(root, lib_id.split(":", 1)[1], lib_id)
        except symbol_derive._Refused as exc:
            out[lib_id] = str(exc).replace("; nothing was written", "")
    if not chains:
        return out
    needed = {symbol.get_string(0): symbol for chain in chains.values() for symbol in chain}
    neutral = {name: f"S{i}" for i, name in enumerate(needed)}  # KiCad may spell a name differently when it rewrites it ({slash})
    renamed = [_renamed(symbol, neutral[name]) for name, symbol in needed.items()]
    for symbol in renamed:
        for parent in se._kids(symbol, "extends"):
            write_layer.set_string(parent, 0, neutral.get(parent.get_string(0) or "", ""))
    upgraded = _upgraded(renamed, version)
    if isinstance(upgraded, str):  # one symbol KiCad does not take fails the whole library
        if len(chains) == 1:
            return {**out, **dict.fromkeys(chains, upgraded)}
        for lib_id in chains:
            out.update(_flattened_as_kicad(root, [lib_id]))
        return out
    for lib_id in chains:
        name = lib_id.split(":", 1)[1]
        try:
            out[lib_id] = symbol_derive._flattened(symbol_derive._chain(upgraded, neutral[name], lib_id), name, lib_id)
        except symbol_derive._Refused as exc:
            out[lib_id] = str(exc).replace("; nothing was written", "")
    return out


def _library_symbols(sheet_file: Path, chosen: dict[str, str], loaded: Iterable[str], roots: dict[Path, SExp] | None = None) -> dict[str, SExp | str]:
    """Per embedded name the library symbol as KiCad reads it in the library file, in KiCad's form, or why it cannot be had.
    It is the raw node of the file, read with the file's own version: KiCad reads the same text differently in another version
    (``~`` as no name, ``~X~`` as an overbar, a second body style without ``body_styles``). A symbol that extends another is
    flattened as KiCad does it (``_flattened_as_kicad``). ``roots`` keeps the libraries read."""
    roots = {} if roots is None else roots
    out: dict[str, SExp | str] = {}
    derived: dict[Path, list[str]] = {}
    groups: dict[int | None, list[tuple[str, SExp]]] = {}
    for name in loaded:
        lib_id = chosen[name]
        file = _library_file(sheet_file, lib_id)
        if file is None:
            out[name] = "its library file cannot be found again"
            continue
        if file not in roots:
            roots[file] = write_layer.load(file)
        found = [s for s in se._kids(roots[file], "symbol") if s.get_string(0) == lib_id.split(":", 1)[1]]
        if len(found) != 1:
            out[name] = f"the library file has {len(found)} symbols of that name"
            continue
        if symbol_libs.parent_of(found[0]):
            derived.setdefault(file, []).append(name)
        else:
            groups.setdefault(_file_version(roots[file]), []).append((name, found[0]))
    with ThreadPoolExecutor(max_workers=4) as pool:  # one kicad-cli run per library file, each on its own scratch file
        flattened = pool.map(lambda file: _flattened_as_kicad(roots[file], list(dict.fromkeys(chosen[n] for n in derived[file]))), derived)
        for names, flat in zip(derived.values(), flattened, strict=True):
            out.update({n: flat[chosen[n]] for n in names})
    for version, items in groups.items():
        out.update(zip([name for name, _ in items], _in_kicads_form([node for _, node in items], version), strict=True))
    return out


@dataclass
class _Judged:
    """The comparison of one embedded copy with its library symbol, both as KiCad reads them."""

    differs: list[str]
    not_drawn: list[str]
    pins_differ: bool
    library: SExp                 # the library symbol in KiCad's form
    entry: SExp | None = None     # what to embed: proven to read in this sheet as the library symbol does in its file
    form: str = ""                # "library": the text of the library file (``symbol_version.said_outright``), "kicad": KiCad's current spelling of it
    why_not: str = ""             # why there is no such entry


def _judge(old_entries: dict[str, SExp], loaded: dict[str, SExp], library: dict[str, SExp | str], sheet_version: int | None) -> dict[str, _Judged | str]:
    """Per embedded name what differs from the library symbol and what a refresh would embed, or why that cannot be told."""
    out: dict[str, _Judged | str] = {n: why for n, why in library.items() if isinstance(why, str)}
    names = [n for n in loaded if n not in out]
    if not names:
        return out
    library = {**library, **{n: symbol_version.without_private(library[n], sheet_version) for n in names}}
    candidates = {n: _renamed(loaded[n], n) if loaded[n].get_string(0) != n else loaded[n] for n in names}
    not_held: dict[str, str] = {}  # what the sheet's file version cannot hold (issue 673)
    for name in names:
        try:
            candidates[name] = symbol_version.fit(symbol_version.said_outright(candidates[name], library[name], sheet_version), sheet_version, loaded[name].get_string(0) or name)
        except SheetAuthoringError as exc:
            not_held[name] = str(exc).replace("; nothing was written", "")
    forms = _in_kicads_form([*(old_entries[n] for n in names), *candidates.values()], sheet_version)
    open_: list[str] = []
    for name, old, new in zip(names, forms, forms[len(names):], strict=False):
        try:
            unflattened = bool(symbol_libs.parent_of(old_entries[name], (loaded[name].get_string(0) or "").split(":", 1)[0]))
        except SheetAuthoringError as exc:
            out[name] = f"the sheet's copy cannot be read: {exc}".replace("; nothing was written", "")
            continue
        if isinstance(old, str) and not unflattened:
            out[name] = old
            continue
        if unflattened:  # KiCad does not take such a copy on its own and gives its parts no pin (issue 607): all of it differs
            judged = _Judged(["extends"], [], True, library[name])
        else:
            judged = _Judged(*_differences(old, library[name]), _pin_census(old) != _pin_census(library[name]), library[name])
        if name in not_held:
            judged.why_not = not_held[name]
        elif not isinstance(new, str) and not _differences(new, library[name])[0]:
            judged.entry, judged.form = candidates[name], "library"
        else:
            open_.append(name)
        out[name] = judged
    # the text of the library file reads otherwise in this sheet's version: KiCad's current spelling may not
    spelled: dict[str, SExp] = {}
    for name in open_:
        try:
            spelled[name] = symbol_version.fit(_renamed(library[name], name), sheet_version, loaded[name].get_string(0) or name)
        except SheetAuthoringError as exc:
            out[name].why_not = str(exc).replace("; nothing was written", "")
    for name, form in zip(spelled, _in_kicads_form(list(spelled.values()), sheet_version) if spelled else [], strict=True):
        odd = form if isinstance(form, str) else ", ".join(_differences(form, library[name])[0][:5])
        if odd:
            out[name].why_not = f"a sheet of file version {sheet_version} cannot hold the copies this tool can make of the library's symbol as KiCad reads it there: {odd}"
        else:
            out[name].entry, out[name].form = spelled[name], "kicad"
    return out


def embeddable(sheet_file: Path, lib_ids: Iterable[str], sheet_version: int | None, left_out: dict[str, list[str]] | None = None) -> dict[str, SExp]:
    """Per ``lib_id`` whose library symbol extends another, or may read otherwise in the sheet than in its older library
    (``symbol_version.reads_otherwise``), the stand-alone copy to embed in a sheet of ``sheet_version``, proven: KiCad
    reads it there as it reads the library symbol with everything it extends (pins, units, body styles, graphics, fields). It is the
    text of the library file, flattened and with body styles and empty texts written out (``symbol_version.said_outright``), or KiCad's current form of it (``_judge``), as the sheet's file version can hold it
    (``symbol_version.fit``; ``left_out`` receives the private fields it lacks then). Anything not proven refuses the call."""
    ids = list(dict.fromkeys(lib_ids))
    files = {i: _library_file(sheet_file, i) for i in ids}
    if None in files.values():
        raise SheetAuthoringError("lib_unresolved", f"the library file of {[i for i, f in files.items() if f is None]} cannot be found; nothing was written")
    roots = {file: write_layer.load(file) for file in dict.fromkeys(files.values())}
    texts = {i: flattened_text(roots[file], i) for i, file in files.items()}
    raw = {i: next(s for s in se._kids(roots[file], "symbol") if s.get_string(0) == i.split(":", 1)[1]) for i, file in files.items()}
    for lib_id, text in texts.items():  # refused under its own code
        symbol_version.fit(text, sheet_version, lib_id)
        if left_out is not None and (names := symbol_version.private_fields_left_out(text, sheet_version)):
            left_out[lib_id] = names
    library = _library_symbols(sheet_file, {i: i for i in ids}, ids, roots)
    judged = _judge(texts, texts, library, sheet_version)
    out: dict[str, SExp] = {}
    for lib_id in ids:
        verdict = judged[lib_id]
        if isinstance(verdict, str) or verdict.entry is None:
            why = verdict if isinstance(verdict, str) else verdict.why_not
            raise SheetAuthoringError(
                "library_symbol_unproven", f"{lib_id} {'extends another symbol' if symbol_libs.parent_of(raw[lib_id]) else 'is from a library of an older file version than the sheet'}, "
                f"and the copy a sheet needs cannot be made of it as KiCad does: {why}; nothing was written", lib_id=lib_id)
        out[lib_id] = verdict.entry
    return out


def _same_text(entry: SExp | None, old: SExp) -> bool:
    return entry is not None and write_layer.serialise(entry, compact=True) == write_layer.serialise(old, compact=True)


def _unexpected(grew: dict[str, int], new_mismatches: set[str], without_private: set[str]) -> dict[str, int]:
    """The ERC growth ``grew`` without the lib_symbol_mismatch findings of parts whose copy lacks private fields (uuids ``without_private``),
    when every part that newly has one is such a part."""
    if not without_private or not new_mismatches <= without_private:
        return grew
    return {kind: n for kind, n in grew.items() if not kind.startswith("lib_symbol_mismatch/")}


def _check_drawn_as_library(refreshed: dict[str, SExp], judged: dict[str, _Judged | str], sheet_version: int | None) -> None:
    """Self-check: each copy now in the tree, read with the sheet's version, is the library symbol as KiCad reads it."""
    for (name, _), form in zip(refreshed.items(), _in_kicads_form(list(refreshed.values()), sheet_version), strict=True):
        odd = form if isinstance(form, str) else ", ".join(_differences(form, judged[name].library)[0][:5])
        if odd:
            raise SheetAuthoringError(
                "write_not_verified", f"check embedded_draws_as_library: the refreshed copy {name} would not draw as the library symbol ({odd}); nothing was written",
                check="embedded_draws_as_library", subject=name)


def refresh(path: str, lib_ids: Any, root_sch: str | None, *, allow_connectivity_change: bool, dry_run: bool) -> dict[str, Any]:
    """Refresh the embedded library symbols of one sheet file (the module doc says what and why)."""
    sheet_file = Path(path)

    def mutate(sheet: se.Sheet, root: SExp) -> se.Outcome:
        wanted = _check_lib_ids(lib_ids)
        table = next(iter(se._kids(root, "lib_symbols")), None)
        entries = se._kids(table, "symbol") if table is not None else []
        names = [e.get_string(0) or "" for e in entries]
        if len(set(names)) != len(names):
            raise SheetAuthoringError("invalid_spec", f"the sheet embeds a library symbol twice ({sorted(n for n in set(names) if names.count(n) > 1)}); nothing was written")
        placed = se._placed(sheet)
        sources = _sources(entries, placed)
        skipped: list[dict] = []
        undecided: list[dict] = []
        shared = {n: ids for n, ids in sources.items() if len(ids) > 1 and (wanted is None or set(ids) & set(wanted))}
        if wanted is None:
            skipped += [{"library_symbol": n, "reason": "not a Library:Symbol name (a lib_name variant or a symbol of this sheet only)"} for n in names if ":" not in n]
            undecided += [{"library_symbol": n, "reason": f"placed symbols of several lib_ids use this copy: {ids}"} for n, ids in shared.items()]
        else:
            missing = [n for n in wanted if not any(n in ids for ids in sources.values())]
            if missing:
                raise SheetAuthoringError(
                    "not_found", f"the sheet embeds no library symbol for {missing}: no copy of that name that is unused or used under it, and no lib_name copy whose placed symbols have that lib_id; "
                    f"nothing was written (it embeds {sorted(names)[:MAX_LISTED]})", not_found=missing)
            if shared:
                name, ids = next(iter(shared.items()))
                raise SheetAuthoringError(
                    "shared_library_symbol", f"placed symbols of several lib_ids {ids} use the embedded copy {name}, so a refresh from one of their libraries would change the others; "
                    "nothing was written. Give each its own library symbol with replace_symbols, or leave them out of lib_ids.", library_symbol=name, lib_ids=ids)
            wanted_set = set(wanted)
        for node in placed:  # nothing to compare and nothing to rewrite: KiCad has no symbol for it either
            lib_id = node.find_children("lib_id")[0].get_string(0)
            if se._lib_name_of(node) not in names and (wanted is None or lib_id in wanted_set):
                undecided.append({"library_symbol": lib_id, "reference": se._ref(node), "uuid": se._uuid(node),
                                  "reason": f"the placed symbol uses the copy {se._lib_name_of(node)!r}, which the sheet does not embed"})
        chosen = {n: ids[0] for n, ids in sources.items() if len(ids) == 1 and (wanted is None or ids[0] in wanted)}

        outcome = se.Outcome()
        erc_memo: dict[str, Any] = {}

        def erc_state() -> tuple[Counter, list[str], set[str]]:
            if "v" not in erc_memo:
                erc_memo["v"] = _erc(sheet, sheet_file, None)
            return erc_memo["v"]

        try:  # kicad-cli's own judgement of which embedded copies differ from the library. If it cannot run, the pin census alone says what is stale; a refresh that finds something still needs the ERC comparison below and ends in kicad_cli_failed, nothing written
            stale_uuids = erc_state()[2]
            erc_read = True
        except kicad_cli.KicadCliError:
            stale_uuids, erc_read = set(), False
        stale_names = {se._lib_name_of(s) for s in placed if se._uuid(s) in stale_uuids}
        refreshed: list[dict] = []
        unchanged: list[str] = []
        not_drawn: list[dict] = []
        embedded: dict[str, SExp] = {}
        removed_pins: list[dict] = []
        without_private: set[str] = set()  # uuids of the parts whose new copy lacks private fields: ERC lists them as lib_symbol_mismatch
        extras: list[dict] = []
        lib_name_users: list[dict] = []
        sheet_version = _file_version(root)
        old_entries = {e.get_string(0) or "": e for e in entries}
        loaded: dict[str, SExp] = {}
        for name, lib_id in chosen.items():
            node, why = _load(sheet_file, lib_id, wanted is not None)
            if node is None:
                skipped.append({"library_symbol": name, "reason": why})
            else:
                loaded[name] = node
        try:
            judged = _judge(old_entries, loaded, _library_symbols(sheet_file, chosen, loaded), sheet_version)
        except kicad_cli.KicadCliError as exc:
            judged = dict.fromkeys(loaded, f"kicad-cli could not compare it: {exc}")
        for name, lib_id in chosen.items():
            users = [s for s in placed if se._lib_name_of(s) == name]
            verdict = judged.get(name, "its library symbol cannot be read (see skipped)")
            if wanted is None and name != lib_id:  # a lib_name copy can be an edit made on the sheet: only a named lib_id touches it
                state = {"differs": None, "reason": verdict} if isinstance(verdict, str) else {"differs": _listed(verdict.differs), "not_drawn_differs": _listed(verdict.not_drawn)}
                if not symbol_version.holds(old_entries[name], sheet_version):
                    state["found_by"] = ["file_version"]
                lib_name_users += [{"library_symbol": lib_id, "reference": se._ref(s), "uuid": se._uuid(s), "lib_name": name, **state} for s in users]
                continue
            if name not in loaded:
                continue
            if isinstance(verdict, str):
                undecided.append({"library_symbol": name, "reason": verdict})
                continue
            reasons = (["erc_lib_symbol_mismatch"] if name in stale_names else []) + (["pins"] if verdict.pins_differ else [])
            if not symbol_version.holds(old_entries[name], sheet_version):
                reasons.append("file_version")
            if not reasons and verdict.differs:
                reasons = ["drawing"]
            if reasons == ["erc_lib_symbol_mismatch"] and symbol_version.private_fields_left_out(loaded[name], sheet_version) and _same_text(verdict.entry, old_entries[name]):
                reasons = []  # ERC misses the private fields that this sheet's version cannot hold; the same copy again would change nothing
                verdict.not_drawn = [*verdict.not_drawn, "private fields the sheet's file version cannot hold"]
            if not reasons:
                if verdict.not_drawn:
                    not_drawn.append({"library_symbol": name, "differs": _listed(verdict.not_drawn)})
                unchanged.append(name)
                continue
            if verdict.entry is None:
                undecided.append({"library_symbol": name, "differs": _listed(verdict.differs), "reason": verdict.why_not})
                continue
            census = _raw_library_census(sheet_file, lib_id)
            if census is not None and _pin_census(loaded[name]) != census:  # what the loader handed over is not what the file holds
                raise SheetAuthoringError(
                    "write_not_verified", f"check embedded_pins_equal_library: {lib_id} as loaded has other pins than the library file; nothing was written",
                    check="embedded_pins_equal_library", subject=name)
            new_entry = verdict.entry
            before = {se._uuid(s): se.pin_positions(root, s, with_type=True) for s in users}
            table.children[table.children.index(old_entries[name])] = new_entry
            outcome.lib_changed.add(name)
            embedded[name] = new_entry
            if symbol_version.private_fields_left_out(loaded[name], sheet_version):
                without_private |= {se._uuid(s) for s in users}
            per_symbol: list[dict] = []
            for node in users:
                who = f"{se._ref(node)} ({se._uuid(node)})"
                unit = se._unit_of(node)
                units = se._library_units(new_entry)
                if unit not in units - {0} and not (unit == 1 and not units - {0}):
                    raise SheetAuthoringError("unit_missing", f"{who} is unit {unit} but the library's {lib_id} has units {sorted(units - {0})}; nothing was written", lib_id=lib_id)
                old_pins = before[se._uuid(node)]
                new_pins = se.pin_positions(root, node, with_type=True)
                pairs, gone = se._pair_pins(old_pins, new_pins, {}, who)
                for pin in gone:
                    removed_pins.append({"library_symbol": lib_id, "reference": se._ref(node), "uuid": se._uuid(node), **_pin_row(pin),
                                         "wired": bool(se._attached(sheet, (pin["x"], pin["y"]), node))})
                moved, renamed = [], []
                for old, new in pairs:
                    if not se._same((old["x"], old["y"]), (new["x"], new["y"])):
                        found = se._attached(sheet, (old["x"], old["y"]), node)
                        moved.append({"pin": new["number"], "name": new["name"], "was": [old["x"], old["y"]], "now": [new["x"], new["y"]], "wired": bool(found)})
                        if found:
                            extras.append({"type": "pin_moved", "reference": se._ref(node), "pin": new["number"], "was": [old["x"], old["y"]],
                                           "now": [new["x"], new["y"]], "attached": found[:5],
                                           "note": "the wires stay where they are; the new pin is not on them"})
                    if (old["name"], old.get("type")) != (new["name"], new.get("type")):
                        renamed.append({"pin": new["number"], "was": {"name": old["name"], "type": old.get("type", "")}, "now": {"name": new["name"], "type": new.get("type", "")}})
                paired_new = {id(n) for _o, n in pairs}
                added = []
                for pin in new_pins:
                    if id(pin) in paired_new:
                        continue
                    found = se._attached(sheet, (pin["x"], pin["y"]), node)
                    added.append({**_pin_row(pin), "wired": bool(found)})
                    if found:
                        extras.append({"type": "new_pin_attached", "reference": se._ref(node), "pin": pin["number"], "at": [pin["x"], pin["y"]], "attached": found[:5]})
                per_symbol.append({"reference": se._ref(node), "uuid": se._uuid(node), "unit": unit, "pins_moved": moved,
                                   "pins_changed": renamed, "pins_added": added, "alternates_lost": _alternates_lost(node, new_entry)})
            refreshed.append({"library_symbol": lib_id, "embedded_as": name, "found_by": reasons, "differs": _listed(verdict.differs), "form": verdict.form,
                              **({"private_fields_left_out": gone} if (gone := symbol_version.private_fields_left_out(loaded[name], sheet_version)) else {}),
                              "placed_symbols": len(users), "symbols": per_symbol})
        if removed_pins:
            raise SheetAuthoringError(
                "pins_removed", f"{len(removed_pins)} placed pin(s) no longer exist in the library symbol "
                f"(first: {removed_pins[0]['reference']}.{removed_pins[0]['pin']} of {removed_pins[0]['library_symbol']}); nothing was written. "
                "Replace those symbols with replace_symbols (pin_map) or delete them, or leave the library symbol out of lib_ids.",
                removed_pins=removed_pins[:MAX_LISTED], count=len(removed_pins))

        if embedded:
            _check_drawn_as_library({e.get_string(0) or "": e for e in se._kids(table, "symbol") if e.get_string(0) in embedded}, judged, sheet_version)

        outcome.report = {
            "refreshed": refreshed, "unchanged": unchanged, "undecided": undecided, "not_drawn_differences": not_drawn, "skipped": skipped, "lib_name_symbols_left": lib_name_users[:MAX_LISTED],
            "count": len(refreshed), "erc_mismatch_read": erc_read,
            "note": "only the embedded copies in this sheet file changed; placed symbols, wires, labels and instance data are untouched; "
                    "other sheet files keep their own copies (call again per sheet)"}
        if not refreshed:
            outcome.no_change = True
            outcome.check_nets = False
            outcome.report["note"] = (
                "nothing to write: the copies under unchanged draw and connect as the library's current symbols"
                + "".join(f"; see {key} for those that {what}" for key, what, found in (
                    ("undecided", "could not be compared or not be brought up to date", undecided), ("skipped", "were not looked at", skipped),
                    ("lib_name_symbols_left", "use a copy of another name, which is refreshed only when lib_ids names the lib_id", lib_name_users),
                    ("not_drawn_differences", "differ in what each placed symbol carries itself", not_drawn)) if found))
            return outcome
        outcome.compare = lambda before, after, removed: [*extras, *se.compare_nets(before, after, removed)]
        erc_before, problems_before, stale_before = erc_state()
        erc_after, _problems_after, stale_after = _erc(sheet, sheet_file, root)
        grew = {f"{t}/{sev}": erc_after[(t, sev)] - erc_before[(t, sev)] for (t, sev) in erc_after if erc_after[(t, sev)] > erc_before[(t, sev)]}
        gone_erc = {f"{t}/{sev}": erc_before[(t, sev)] - erc_after[(t, sev)] for (t, sev) in erc_before if erc_before[(t, sev)] > erc_after[(t, sev)]}
        outcome.report["erc"] = {"library_problems": problems_before, "total_before": sum(erc_before.values()), "total_after": sum(erc_after.values()), "increased": grew, "decreased": gone_erc,
                                 "lib_symbol_mismatch_before": sum(n for (t, _s), n in erc_before.items() if t == "lib_symbol_mismatch"),
                                 "lib_symbol_mismatch_after": sum(n for (t, _s), n in erc_after.items() if t == "lib_symbol_mismatch"),
                                 **title_block.erc_scope(sheet.standalone)}
        grew = _unexpected(grew, stale_after - stale_before, without_private)
        if grew and not allow_connectivity_change:
            raise SheetAuthoringError(
                "erc_changed", f"the refresh would add ERC violations ({grew}); nothing was written. Check them (a new pin that is not connected is one), "
                "then repeat with allow_connectivity_change true if that is meant.", erc=outcome.report["erc"])
        return outcome

    result = se.run(path, root_sch, mutate, allow_connectivity_change=allow_connectivity_change, dry_run=dry_run)
    if result.get("ok") and dry_run:
        result["would_refresh"] = result.pop("refreshed")
    return result
