"""Derive library symbols with extra hidden stacked pins into a project library (issue 515, tool ``derive_symbols``).

A symbol with fewer pins than its footprint has pads leaves pads without a net. The usual repair is KiCad's own
pattern (``Transistor_FET:Q_NMOS_SSSGD``: pins 2 and 3 hidden on pin 1): one more pin per pad, hidden, at the
position and with the name of a visible pin. KiCad joins pins of one symbol that share a point, and its ERC skips a
pair of them when name and position agree and the types are equal or one is passive (``SCH_PIN::IsStacked``).

How a derived symbol is made:

* the source library is copied to a scratch folder and rewritten by ``kicad-cli sym upgrade``, so every node read
  here has the form this KiCad writes; the source file itself is only read;
* a symbol that ``extends`` another becomes a stand-alone symbol, by the rules of KiCad's ``LIB_SYMBOL::Flatten``;
* each added pin is a copy of the pin it is stacked on, in the same unit block, with its own number,
  ``(hide yes)`` and no alternate names. It is ``passive`` when its target is a driver for ERC anyway or ``power_in``
  (which only a ``power_out`` pin drives), else of its target's type: KiCad counts a passive pin as a driver, so on an
  ``input`` it would hide the error that nothing drives the net.

What is proven before anything is written, on scratch files with kicad-cli (``_prove``):

* ``source_matches_library``: KiCad finds no difference between the flattened source and what it makes itself of the
  source library (ERC's ``lib_symbol_mismatch`` runs ``Flatten`` and compares the texts of the fields both have, pins, shapes and unit count; it
  does not compare flags such as ``in_bom``, and it misses a field only one of them has);
* ``settings_kept``: read from the nodes, not shown by KiCad: the derived symbol has the flags and pin display settings
  of the root symbol and exactly the fields of the source and the symbols it extends;
* ``drawing_unchanged``: the SVG of each unit is that of the source's root symbol, fields set equal (``sym export
  svg`` draws the root's body with the symbol's own fields only, so inherited fields are left to the check above);
* ``every_pin_on_its_net``: in the netlist of a sheet with a label on every pin position, every pin of the source is
  on the net it was on, every added pin is on the net of its target, and there is no other pin;
* ``erc_unchanged``: on that sheet, where each net also has an ``input`` pin of a test point, ERC counts the same
  findings of each type for the derived symbol as for its source. The one exception is counted exactly: a pin added on
  an ``unspecified`` target repeats that target's ``pin_to_pin`` warning with the test point, once per placed unit;
* KiCad loads the project library as it is, and as it will be before it replaces the old one.

The saved library is then reloaded and compared node for node before it replaces the old one.

Whatever these rules do not cover is refused; a call derives all its symbols or none.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import re
import shutil
import tempfile
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import _self_check, kicad_cli, part_adoption, pin_pad_check, sheet_editing, spec_check, symbol_libs, write_layer
from boardproof.footprint_proof import ProvenResolver
from boardproof.sheet_authoring import SheetAuthoringError, refusal
from boardproof.sheet_tree import property_parts

DEFAULT_LIBRARY = "derived_symbols"

_KEYS = {"lib_id", "name", "stacked_pins", "footprint"}
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*")
_NUMBER = re.compile(r"[A-Za-z0-9_.+-]+")
_MANDATORY = ("Reference", "Value", "Footprint", "Datasheet", "Description")
_DEFAULT_FLAGS = {"exclude_from_sim": "no", "in_bom": "yes", "on_board": "yes", "in_pos_files": "yes"}
_SHEET_VERSION = 20250114
_PASSIVE_ON = {"passive", "output", "power_out", "tri_state", "bidirectional", "power_in"}
_STEP_MM = 2540.0  # between the units on the scratch sheet: far more than any symbol is wide


class _Refused(SheetAuthoringError):
    """A refusal; nothing was written unless ``details`` says so."""


def _kids(node: SExp, name: str) -> list[SExp]:
    return [c for c in node.children if not c.is_atom and c.name == name]


def _text(node: SExp | None) -> str:
    value = node.get_string(0) if node is not None else None
    return "" if value is None else str(value)


def _child_text(node: SExp, name: str) -> str:
    found = _kids(node, name)
    return _text(found[0]) if found else ""


# --------------------------------------------------------------------------- the request


def _check_specs(symbols: Any) -> list[dict]:
    if not isinstance(symbols, list) or not symbols:
        raise _Refused("invalid_spec", "symbols must be a non-empty list of {lib_id, name, stacked_pins, footprint?} objects")
    names: Counter = Counter()
    for i, spec in enumerate(symbols):
        where = f"symbols[{i}]"
        if not isinstance(spec, dict):
            raise _Refused("invalid_spec", f"{where} must be an object")
        if set(spec) - _KEYS or not {"lib_id", "name", "stacked_pins"} <= set(spec):
            raise _Refused("invalid_spec", f"{where} needs lib_id, name and stacked_pins and may have footprint; it has {sorted(map(str, spec))}{spec_check.hint(spec, _KEYS)}")
        lib_id, name, stacks = spec["lib_id"], spec["name"], spec["stacked_pins"]
        nick, _, symbol = lib_id.partition(":") if isinstance(lib_id, str) else ("", "", "")
        if not nick or not symbol:
            raise _Refused("invalid_spec", f"{where}.lib_id must have the form Library:Symbol")
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise _Refused("invalid_spec", f"{where}.name {name!r} must be letters, digits, '_', '.', '+' or '-' and start with a letter or digit")
        names[name] += 1
        if not isinstance(stacks, dict) or not stacks:
            raise _Refused("invalid_spec", f"{where}.stacked_pins must map a pin number of the symbol to the list of pin numbers to stack on it")
        added: list[str] = []
        for target, numbers in stacks.items():
            if not isinstance(target, str) or not target or not isinstance(numbers, list) or not numbers:
                raise _Refused("invalid_spec", f"{where}.stacked_pins must map a pin number (string) to a non-empty list of pin numbers")
            for number in numbers:
                if not isinstance(number, str) or not _NUMBER.fullmatch(number):
                    raise _Refused("invalid_spec", f"{where}.stacked_pins: {number!r} is not a pin number of letters, digits, '_', '.', '+' or '-' (a string; one entry per pin, no range)")
                added.append(number)
        twice = sorted(n for n, count in Counter(added).items() if count > 1)
        if twice:
            raise _Refused("invalid_spec", f"{where}.stacked_pins adds pin number(s) {twice} more than once")
        footprint = spec.get("footprint")
        if footprint is not None:
            fp_nick, _, fp_name = footprint.partition(":") if isinstance(footprint, str) else ("", "", "")
            if not fp_nick or not fp_name or footprint != footprint.strip() or not footprint.isprintable():
                raise _Refused("invalid_spec", f"{where}.footprint must have the form Library:Footprint")
    twice = sorted(n for n, count in names.items() if count > 1)
    if twice:
        raise _Refused("invalid_spec", f"symbols gives the name(s) {twice} more than once")
    return symbols


def _target(project_dir: Any, library_name: Any, library_dir: Any) -> tuple[Path, Path]:
    """The project folder and the library file, proven to lie inside it and outside every KiCad install."""
    problem = part_adoption._library_names_problem(library_name, library_dir)
    if problem:
        raise _Refused("invalid_spec", problem)
    if not isinstance(project_dir, str) or not project_dir:
        raise _Refused("invalid_spec", "project_dir must be the folder that holds the .kicad_pro")
    project = Path(project_dir).resolve()
    if not project.is_dir() or not any(project.glob("*.kicad_pro")):
        raise _Refused("not_a_project", f"{project} holds no .kicad_pro, so it is not a KiCad project folder; nothing was written")
    library = part_adoption._library_paths(project, library_name, library_dir)["symbols"]
    if not library.resolve().is_relative_to(project) or library.is_symlink():
        raise _Refused("outside_project", f"{library} is a link or leads out of the project folder; nothing was written")
    if any(library.resolve().is_relative_to(d.resolve()) for d in symbol_libs.kicad_symbol_dirs()):
        raise _Refused("installed_library", f"{library} lies in KiCad's installed symbol folder, which is never written")
    return project, library


def _registration(project: Path, library: Path) -> bool:
    """True when the project's sym-lib-table already lists ``library`` under its own name; False when it can be added."""
    from boardproof.toolsets import library as tables

    path = tables._find_table_path(project, "sym")
    link = tables._link(path)
    if link is not None:
        raise _Refused(tables.LIB_TABLE_IS_A_LINK, tables._refusal(tables.LIB_TABLE_IS_A_LINK, path, link))
    try:
        table = tables._read_table(path, "sym")
    except tables._TableUnreadable as exc:
        raise _Refused(tables.LIB_TABLE_UNPARSEABLE, tables._refusal(tables.LIB_TABLE_UNPARSEABLE, path, exc)) from exc
    rows = tables._entries(table)
    named = [value for row in table.read.rows for key, value in row.members if key == "name" and value == library.stem]
    ours = [r for r in rows if r["resolved_path"] is not None and Path(r["resolved_path"]).resolve() == library.resolve()]
    if not named and not ours:
        _check_name(project, library.stem, registered=False)
        return False
    if len(named) == 1 and len(ours) == 1 and ours[0]["name"] == library.stem and not ours[0]["disabled"]:
        _check_name(project, library.stem, registered=True)
        return True
    raise _Refused(
        "library_name_taken",
        f"the project's sym-lib-table has the name {library.stem!r} for another library, lists {library.name} under another "
        "name, or has its row disabled; pass another library_name. Nothing was written",
    )


class _SymbolTables(ProvenResolver):
    kind = "sym"


def _check_name(project: Path, name: str, registered: bool) -> None:
    """Refuse a nickname that KiCad has for another library: the project's row would hide it, or be hidden. A library
    the project already has ``registered`` may share its name with an installed or global one: that row hides it anyway,
    so only a second row in the project's own tables counts. Every table
    KiCad reads must be understood in full (``footprint_proof``); one that is not leaves the name unproven."""
    try:
        own, everyone = _SymbolTables(project).declared_names()
    except Exception as exc:  # noqa: BLE001 - Unproven, or a kicad-cli that does not run: nothing is known then
        raise _Refused("library_name_unproven", f"it is not known whether the library name {name!r} is free: {exc}; nothing was written") from exc
    installed = {f.stem for folder in symbol_libs.kicad_symbol_dirs() for f in folder.glob("*.kicad_sym")}
    if own.count(name) != registered or (not registered and name in {*everyone, *installed}):
        raise _Refused("library_name_taken", f"KiCad already has another library named {name!r}, and a project library of that name would hide it. Pass another library_name; nothing was written")


# --------------------------------------------------------------------------- the source symbol


def _source_file(project: Path, lib_id: str) -> Path:
    nick = lib_id.split(":", 1)[0]
    found = symbol_libs.resolve_symbol_libraries(project / "x.kicad_sch", [lib_id])
    if found.problems:
        raise _Refused("lib_unresolved", f"cannot resolve {lib_id!r}: {found.reason}; nothing was written", lib_id=lib_id)
    folders = [f / f"{nick}.kicad_sym" for f in symbol_libs.kicad_symbol_dirs()]
    files = [found.files[nick]] if nick in found.files else [f for f in folders if f.is_file()]
    if not files:
        raise _Refused("lib_unresolved", f"no library file found for {lib_id!r}; nothing was written", lib_id=lib_id)
    return files[0]


def _normalised(source: Path, scratch: Path) -> tuple[Path, SExp]:
    """A copy of ``source`` in the form this kicad-cli writes, and its tree."""
    scratch.mkdir(parents=True)
    copied = scratch / source.name
    shutil.copyfile(source, copied)
    copied.chmod(0o644)
    proc = kicad_cli._run(["sym", "upgrade", "--force", str(copied)])
    if proc.returncode != 0:
        raise _Refused("source_unreadable", f"KiCad cannot load {source}: {(proc.stdout + proc.stderr).strip()[-500:]}; nothing was written")
    return copied, write_layer.load(copied)


def _chain(root: SExp, name: str, lib_id: str) -> list[SExp]:
    """The symbol ``name`` and every symbol it extends, itself first."""
    chain: list[SExp] = []
    seen: set[str] = set()
    while name:
        found = [s for s in _kids(root, "symbol") if _text(s) == name]
        if name in seen:
            raise _Refused("symbol_not_found", f"{lib_id}: {name!r} extends itself, directly or through others; nothing was written", lib_id=lib_id)
        if len(found) != 1:
            raise _Refused("symbol_not_found", f"{lib_id}: the library has {len(found)} symbols named {name!r}; nothing was written", lib_id=lib_id)
        seen.add(name)
        chain.append(found[0])
        try:
            name = symbol_libs.parent_of(found[0])
        except SheetAuthoringError as exc:
            raise _Refused(exc.code, f"{lib_id}: {exc}", lib_id=lib_id) from exc
    return chain


def _flattened(chain: list[SExp], name: str, lib_id: str) -> SExp:
    """The stand-alone symbol ``name`` with everything ``chain`` gives it (KiCad's ``LIB_SYMBOL::Flatten``)."""
    root = chain[-1]
    if len(chain) > 1 and any(_kids(s, "embedded_files") for s in chain[:-1]):
        raise _Refused("unsupported_symbol", f"{lib_id} extends another symbol and holds embedded files of its own; not supported, nothing was written", lib_id=lib_id)
    if len(chain) > 2 and any(_child_text(root, k) not in ("", v) for k, v in _DEFAULT_FLAGS.items()):
        # KiCad takes these flags from the symbol directly above, which cannot store them in the file
        raise _Refused("unsupported_symbol", f"{lib_id} extends over more than one level from a symbol with a flag such as in_bom changed; not supported, nothing was written", lib_id=lib_id)
    out = copy.deepcopy(root)
    write_layer.set_string(out, 0, name)
    for unit in _kids(out, "symbol"):
        write_layer.set_string(unit, 0, f"{name}_" + "_".join(_text(unit).rsplit("_", 2)[1:]))
    for derived in reversed(chain[:-1]):
        for prop in _kids(derived, "property"):
            key, value, _private = property_parts(prop)
            if not value and (key in _MANDATORY or key in ("ki_keywords", "ki_fp_filters")):
                continue  # KiCad keeps the parent's
            _put_property(out, copy.deepcopy(prop))
    return out


def _put_property(symbol: SExp, prop: SExp) -> None:
    """Replace the property of the same name, or add ``prop`` after the last one."""
    at = [i for i, c in enumerate(symbol.children) if not c.is_atom and c.name == "property"]
    for i in at:
        if property_parts(symbol.children[i])[0] == property_parts(prop)[0]:
            symbol.children[i] = prop
            return
    symbol.children.insert(at[-1] + 1 if at else 1, prop)


# --------------------------------------------------------------------------- the added pins


def _hidden(pin: SExp) -> bool:
    return any(c.is_atom and str(c.value) == "hide" for c in pin.children) or _child_text(pin, "hide") == "yes"


def _pins(symbol: SExp) -> list[tuple[SExp, SExp]]:
    """``(unit block, pin)`` of every pin."""
    return [(unit, pin) for unit in _kids(symbol, "symbol") for pin in _kids(unit, "pin")]


def _unit_of(block: SExp) -> int:
    return int(_text(block).rsplit("_", 2)[1])


def _units(symbol: SExp) -> list[int]:
    """The units that can be placed; a symbol with common parts only is placed as unit 1."""
    return sorted({_unit_of(b) for b in _kids(symbol, "symbol")} - {0}) or [1]


def _stacked(like: SExp, number: str) -> SExp:
    """A hidden copy of the pin ``like`` with the number ``number``, passive where that drives nothing new."""
    pin = copy.deepcopy(like)
    if str(pin.get_string(0)) in _PASSIVE_ON:
        write_layer.set_symbol(pin, 0, "passive")
    pin.children[:] = [c for c in pin.children if c.is_atom or c.name not in ("alternate", "hide")]
    write_layer.set_string(_kids(pin, "number")[0], 0, number)
    at = next(i for i, c in enumerate(pin.children) if not c.is_atom and c.name == "length") + 1
    pin.children.insert(at, SExp.list("hide", write_layer.symbol("yes")))
    return pin


def _add_pins(symbol: SExp, stacks: dict[str, list[str]], lib_id: str) -> list[dict]:
    """Add the pins to ``symbol`` in place; one record per added pin."""
    if _kids(symbol, "power"):
        raise _Refused("unsupported_symbol", f"{lib_id} is a power symbol; it has no footprint to match, nothing was written")
    if _kids(symbol, "body_styles") or any(_text(u).rsplit("_", 1)[1] not in ("0", "1") for u in _kids(symbol, "symbol")):
        raise _Refused("unsupported_symbol", f"{lib_id} has an alternate body style (De Morgan); not supported, nothing was written")
    pins = _pins(symbol)
    have = [_child_text(p, "number") for _u, p in pins]
    if any("[" in n or "," in n for n in have):
        raise _Refused("unsupported_symbol", f"{lib_id} uses KiCad's stacked pin notation ({[n for n in have if '[' in n or ',' in n]}); not supported, nothing was written")
    twice = sorted(n for n, count in Counter(have).items() if count > 1)
    if twice:  # ERC leaves out its comparison with the library for such a symbol, so the flattening would go unproven
        raise _Refused("unsupported_symbol", f"{lib_id} has more than one pin numbered {twice}; not supported, nothing was written")
    records = []
    for target, numbers in stacks.items():
        taken = sorted(set(numbers) & set(have))
        if taken:
            raise _Refused("pin_number_taken", f"{lib_id} already has pin(s) {taken}; nothing was written", lib_id=lib_id, pins=taken)
        found = [(u, p) for u, p in pins if _child_text(p, "number") == target]
        if not found:
            raise _Refused("pin_not_found", f"{lib_id} has no pin numbered {target!r} to stack on; its pins are {sorted(set(have), key=pin_pad_check._order)}; nothing was written", lib_id=lib_id)
        block, pin = found[0]
        kind = str(pin.get_string(0))
        if _hidden(pin):
            raise _Refused("unsupported_pin", f"{lib_id} pin {target} is hidden; name the visible pin it is stacked under, nothing was written", lib_id=lib_id)
        if kind in ("no_connect", "free"):
            raise _Refused("unsupported_pin", f"{lib_id} pin {target} is of type {kind}, so it stands for no connection; nothing was written", lib_id=lib_id)
        at = next(i for i, c in enumerate(block.children) if c is pin)
        for offset, number in enumerate(numbers, start=1):
            new = _stacked(pin, number)
            block.children.insert(at + offset, new)
            records.append({"number": number, "stacked_on": target, "name": _child_text(pin, "name"), "type": _text(new),
                            "hidden": True, "unit": _unit_of(block)})
    return records


# --------------------------------------------------------------------------- the proof


def _library(version: SExp, symbols: list[SExp]) -> SExp:
    return SExp.list("kicad_symbol_lib", copy.deepcopy(version), SExp.list("generator", write_layer.string("boardproof")), *symbols)


def _exported(which: list[str], library: Path, what: str, out: Path) -> dict[str, str]:
    """KiCad's own SVGs by file name without the extension, each without its title line (file name and date)."""
    out.mkdir(parents=True)
    proc = kicad_cli._run(["sym", "export", "svg", *which, "--output", str(out), str(library)])
    files = list(out.glob("*.svg"))
    if proc.returncode != 0 or not files:
        raise _Refused("write_not_verified", f"check drawing_unchanged: kicad-cli drew no SVG of {what}: {(proc.stdout + proc.stderr).strip()[-500:]}; nothing was written", check="drawing_unchanged")
    return {f.stem: re.sub(r"<title>.*?</title>", "", f.read_text(encoding="utf-8"), flags=re.DOTALL) for f in files}


def _drawings(library: Path, name: str, out: Path) -> list[str]:
    """KiCad's own SVG of each unit of ``name``."""
    return sorted(_exported(["--symbol", name], library, repr(name), out).values())


def _library_drawings(library: Path, names: list[str], out: Path) -> dict[str, list[str]]:
    """``_drawings`` of each of ``names``, with one kicad-cli run for the whole ``library``: for a small library whose names
    are plain (``_NAME``) and have one body style, so that a file is called ``<name>_unit<n>.svg`` (measured). Names that
    differ only in case can share a file, so each is drawn alone then."""
    if len(names) == 1 or len({n.casefold() for n in names}) != len(names):
        return {name: _drawings(library, name, out / str(i)) for i, name in enumerate(names)}
    drawn: dict[str, list[str]] = {name: [] for name in names}
    for file, text in _exported([], library, "any symbol", out).items():
        name = re.sub(r"_unit[0-9]+$", "", file)
        if name in drawn:
            drawn[name].append(text)
    for name, texts in drawn.items():  # kicad-cli can leave a symbol out and still exit 0
        if not texts:
            raise _unproven("drawing_unchanged", f"kicad-cli drew no SVG of {name!r}")
    return {name: sorted(texts) for name, texts in drawn.items()}


def _with_fields_of(symbol: SExp, other: SExp) -> SExp:
    out = copy.deepcopy(symbol)
    out.children[:] = [c for c in out.children if c.is_atom or c.name != "property"]
    for prop in _kids(other, "property"):
        out.children.insert(1, copy.deepcopy(prop))
    return out


def _tap_symbol() -> SExp:
    n, s, num = SExp.list, write_layer.string, write_layer.number
    pin = n("pin", write_layer.symbol("input"), write_layer.symbol("line"), n("at", num(0), num(0), num(0)), n("length", num(0)),
            n("name", s("TAP")), n("number", s("1")))
    return n("symbol", s("TAP"), n("property", s("Reference"), s("TP"), n("at", num(0), num(0), num(0))),
             n("property", s("Value"), s("TAP"), n("at", num(0), num(0), num(0))), n("symbol", s("TAP_1_1"), pin))


def _scratch_sheet(symbols: list[SExp], names: list[str], libraries: list[Path | SExp], version: SExp, folder: Path) -> Path:
    """A project with every unit of every symbol placed once (``X<i>``), and on each pin position a global label and a
    one-pin test point: without a second part on the net, ERC's ``isolated_pin_label`` would depend on the pin count.
    Its pin is an input, so ERC also shows whether anything drives the net.
    Symbol i is placed as ``S<i>:<names[i]>`` with ``libraries[i]`` registered under that nickname."""
    from boardproof.toolsets import library as tables

    n, s, num, sym = SExp.list, write_layer.string, write_layer.number, write_layer.symbol
    folder.mkdir(parents=True)
    write_layer.save_project({"meta": {"filename": "p.kicad_pro", "version": 3}}, folder / "p.kicad_pro")
    tap = _tap_symbol()
    root_id = str(uuid.uuid4())
    embedded = n("lib_symbols")
    root = n("kicad_sch", n("version", num(_SHEET_VERSION)), n("generator", s("boardproof")), n("uuid", s(root_id)),
             n("paper", s("A4")), embedded)

    def embed(symbol: SExp, nick: str, name: str, source: Path | SExp) -> None:
        file = folder / f"{nick}.kicad_sym"
        if isinstance(source, Path):
            shutil.copyfile(source, file)
        else:
            write_layer.save(source, file)
        row = tables._register_one(folder, file, "sym", nick)
        if row.get("status") != "ok":
            raise _unproven("source_matches_library", f"the scratch library table was not written: {row.get('reason')}")
        copied = copy.deepcopy(symbol)
        write_layer.set_string(copied, 0, f"{nick}:{name}")
        for block in _kids(copied, "symbol"):
            write_layer.set_string(block, 0, f"{name}_" + "_".join(_text(block).rsplit("_", 2)[1:]))
        embedded.append(copied)

    def place(lib: str, ref: str, unit: int, x: float, y: float) -> None:
        root.append(n(
            "symbol", n("lib_id", s(lib)), n("at", num(x), num(y), num(0)), n("unit", num(unit)),
            n("in_bom", sym("yes")), n("on_board", sym("yes")), n("dnp", sym("no")), n("uuid", s(str(uuid.uuid4()))),
            n("property", s("Reference"), s(ref), n("at", num(x), num(y), num(0))),
            n("property", s("Value"), s(lib), n("at", num(x), num(y), num(0))),
            n("instances", n("project", s("p"), n("path", s(f"/{root_id}"), n("reference", s(ref)), n("unit", num(unit))))),
        ))

    embed(tap, "TAPS", "TAP", _library(version, [tap]))
    taps = 0
    for i, symbol in enumerate(symbols):
        embed(symbol, f"S{i}", names[i], libraries[i])
        for unit in _units(symbol):
            x0, y0 = _STEP_MM * unit, _STEP_MM * i
            place(f"S{i}:{names[i]}", f"X{i}", unit, x0, y0)
            spots: dict[tuple[float, float], str] = {}
            for block, pin in _pins(symbol):
                if _unit_of(block) in (0, unit):
                    at = _kids(pin, "at")[0]
                    x, y = float(at.get_float(0)), float(at.get_float(1))
                    spots.setdefault((x, y), f"X{i}_U{_unit_of(block)}_{x:g}_{y:g}")
            for (x, y), text in spots.items():
                taps += 1
                px, py = round(x0 + x, 6), round(y0 - y, 6)
                root.append(n("global_label", s(text), n("shape", sym("passive")), n("at", num(px), num(py), num(0)),
                              n("uuid", s(str(uuid.uuid4())))))
                place("TAPS:TAP", f"TP{taps}", 1, px, py)
    return write_layer.save(root, folder / "p.kicad_sch")


def _erc(sheet: Path) -> Counter:
    report = kicad_cli.run_erc(sheet)
    return Counter((v.get("type"), v.get("severity")) for sh in report["sheets"] for v in sh["violations"])


def _unproven(check: str, why: str) -> _Refused:
    return _Refused("write_not_verified", f"check {check}: {why}; nothing was written", check=check)


def _settings(symbol: SExp) -> list[str]:
    """Everything of a symbol but its name, fields and unit blocks: flags, pin display, embedded files."""
    return sorted(_self_check.node_text(c) for c in symbol.children if not c.is_atom and c.name not in ("property", "symbol"))


def _prove(plans: list[dict], scratch: Path) -> None:
    """Raise unless every derived symbol is shown to be its source plus the stacked pins (the module doc lists how)."""
    for plan in plans:
        fields = sorted(property_parts(p)[0] for p in _kids(plan["node"], "property"))
        if _settings(plan["node"]) != _settings(plan["root"]) or fields != plan["fields"]:
            raise _unproven("settings_kept", f"the flags or the field names of {plan['name']!r} are not those of {plan['lib_id']}")
    library = scratch / "proof.kicad_sym"
    scratch.mkdir(parents=True)
    write_layer.save(_library(plans[0]["version"], [_with_fields_of(p["node"], p["root"]) for p in plans]), library)
    derived = _library_drawings(library, [p["name"] for p in plans], scratch / "derived")
    sources: dict[tuple[Path, str], list[str]] = {}  # one run per source symbol: its library can be large, and several plans can share it
    for plan in plans:
        source = (plan["source_copy"], _text(plan["root"]))
        if source not in sources:
            sources[source] = _drawings(*source, scratch / f"source{len(sources)}")
        if sources[source] != derived[plan["name"]]:
            raise _unproven("drawing_unchanged", f"KiCad draws {plan['name']!r} differently from {plan['lib_id']}")

    def measure(derived: bool) -> tuple[dict[str, frozenset], Counter]:
        sheet = _scratch_sheet(
            [p["node" if derived else "base"] for p in plans], [p["name" if derived else "source_name"] for p in plans],
            [_library(p["version"], [p["node"]]) if derived else p["source_copy"] for p in plans], plans[0]["version"], scratch / f"sheet{derived:d}")
        return sheet_editing.nets_from(sheet), _erc(sheet)

    with ThreadPoolExecutor(max_workers=2) as pool:  # two kicad-cli runs on two separate scratch projects
        (before, erc_before), (after, erc_after) = pool.map(measure, (False, True))
    differs = {kind for kind, _severity in [*erc_before, *erc_after] if kind in ("lib_symbol_mismatch", "lib_symbol_issues")}
    if differs:
        raise _unproven("source_matches_library", f"kicad-cli's ERC reports {sorted(differs)}: a symbol is not what KiCad makes of its library")
    listed = {node for nodes in before.values() for node in nodes if node[0].startswith("X")}
    pins = {(f"X{i}", _child_text(p, "number")) for i, plan in enumerate(plans) for _u, p in _pins(plan["base"])}
    if listed != pins:
        raise _unproven("every_pin_on_its_net", f"kicad-cli's netlist of the source symbols and their pins differ in {_named(listed ^ pins, plans)}")
    expected = {}
    for net, nodes in before.items():
        extra = {(f"X{i}", r["number"]) for i, p in enumerate(plans) for r in p["added_pins"] if (f"X{i}", r["stacked_on"]) in nodes}
        expected[net] = nodes | extra
    if after != expected:
        wrong = {node for net in {*after, *expected} for node in after.get(net, frozenset()) ^ expected.get(net, frozenset())}
        raise _unproven("every_pin_on_its_net", f"kicad-cli's netlist puts these pins on another net than expected: {_named(wrong, plans)}")
    unspecified = sum(
        len(_units(p["base"])) if r["unit"] == 0 else 1  # a pin common to all units is placed with each of them
        for p in plans for r in p["added_pins"] if _type_of(p["base"], r["stacked_on"]) == "unspecified")
    if erc_after != erc_before + Counter({("pin_to_pin", "warning"): unspecified}):
        changed = (erc_after - erc_before) + (erc_before - erc_after)
        raise _unproven("erc_unchanged", f"kicad-cli's ERC of the derived symbols differs from that of their sources: {sorted(map(str, changed))}")


def _type_of(symbol: SExp, number: str) -> str:
    return next(_text(p) for _u, p in _pins(symbol) if _child_text(p, "number") == number)


def _named(nodes: set[tuple[str, str]], plans: list[dict]) -> list[str]:
    return sorted(f"{plans[int(ref[1:])]['name']} pin {number}" if ref.startswith("X") else f"{ref} pin {number}" for ref, number in nodes)


def _pad_check(project: Path, symbol: SExp) -> dict:
    """The derived pin numbers against the copper pads of the symbol's library footprint (as in ``replace_symbols``)."""
    from boardproof import footprint_proof

    footprint = part_adoption._properties(symbol).get("Footprint", "")
    check: dict[str, Any] = {"status": "unknown", "footprint": footprint or None}
    if not footprint:
        return {**check, "reason": "no footprint is assigned to the symbol, so there are no pads to compare"}
    try:
        resolver = footprint_proof.ProvenResolver(project)
    except Exception as exc:  # noqa: BLE001 - without the version or configuration folder nothing is proven
        return {**check, "reason": f"the library tables cannot be located: {type(exc).__name__}: {exc}"}
    pads, reason = sheet_editing._footprint_pad_numbers(resolver, footprint)
    if pads is None:
        return {**check, "reason": reason}
    pins = {_child_text(p, "number") for _u, p in _pins(symbol)}
    no_pin, no_pad = (sorted(d, key=pin_pad_check._order) for d in (pads - pins, pins - pads))
    return {**check, "status": "mismatch" if no_pin or no_pad else "ok", "pads_without_pin": no_pin, "pins_without_pad": no_pad}


# --------------------------------------------------------------------------- the call


def _plan(project: Path, spec: dict, scratch: Path, sources: dict[Path, tuple[Path, SExp]]) -> dict:
    lib_id, name = spec["lib_id"], spec["name"]
    source = _source_file(project, lib_id)
    if source not in sources:
        sources[source] = _normalised(source, scratch / f"source{len(sources)}")
    copied, root = sources[source]
    source_name = lib_id.split(":", 1)[1]
    if not any(_text(s) == source_name for s in _kids(root, "symbol")):
        if hint := symbol_libs.embedded_hint(project / "x.kicad_sch", [lib_id]):
            raise _Refused("symbol_not_found", f"{lib_id}: the library has 0 symbols named {source_name!r}; nothing was written.{hint}", lib_id=lib_id)
    chain = _chain(root, source_name, lib_id)
    base = _flattened(chain, name, lib_id)
    node = copy.deepcopy(base)
    records = _add_pins(node, spec["stacked_pins"], lib_id)
    if spec.get("footprint") is not None:
        fields = [p for p in _kids(node, "property") if property_parts(p)[0] == "Footprint"]
        if len(fields) != 1:
            raise _Refused("unsupported_symbol", f"{lib_id} has {len(fields)} Footprint fields; nothing was written")
        write_layer.set_string(fields[0], 1, spec["footprint"])
    return {"lib_id": lib_id, "name": name, "source_file": source, "source_copy": copied, "source_name": source_name,
            "extends": [_text(s) for s in chain[1:]], "version": _kids(root, "version")[0],
            "fields": sorted({property_parts(p)[0] for s in chain for p in _kids(s, "property")}),
            "root": chain[-1], "base": base, "node": node, "added_pins": records}


def _sha(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def _merged(library: Path, plans: list[dict]) -> tuple[SExp, SExp, list[SExp]]:
    """The library as it is (empty when new), as it will be, and the symbols added to it."""
    version = plans[0]["version"]
    if library.exists():
        try:
            before = write_layer.load(library)
        except Exception as exc:  # noqa: BLE001 - whatever the reader says, the file is not a library to extend
            raise _Refused("library_unreadable", f"{library.name} cannot be read: {exc}; nothing was written") from exc
        if before.name != "kicad_symbol_lib":
            raise _Refused("library_unreadable", f"{library.name} is not a symbol library; nothing was written")
        found = _child_text(before, "version")
        if found != _text(version):
            raise _Refused("library_version_differs", f"{library.name} has file version {found or 'none'}, this KiCad writes {_text(version)}, and a symbol copied between versions can change its meaning; pass another library_name. Nothing was written")
        write_layer.parse_check(library, "sym")
    else:
        before = _library(version, [])
    after, added = copy.deepcopy(before), []
    for plan in plans:
        same = [s for s in _kids(before, "symbol") if _text(s) == plan["name"]]
        if not same:
            after.append(plan["node"])
            added.append(plan["node"])
        elif len(same) > 1 or _self_check.node_text(same[0]) != _self_check.node_text(plan["node"]):
            raise _Refused("symbol_exists", f"{library.name} already has another symbol {plan['name']!r}; it is never overwritten, pass another name. Nothing was written", name=plan["name"])
        plan["status"] = "derived" if not same else "already_present"
    return before, after, added


def _save(library: Path, before: SExp, after: SExp, added: list[SExp], digest: str | None) -> None:
    def verify(temp: Path) -> None:
        found = _self_check.reload_differences(source=before, removed=[], written=added, memory=after, reloaded=write_layer.load(temp))
        if found["missing"] or found["unexpected"]:
            raise _unproven("reload", f"the new {library.name} does not read back as planned ({_self_check.describe(found)})")
        if _sha(library) != digest:
            raise _Refused("drift_detected", f"{library.name} changed on disk during the call; nothing was written, call again")

    made = [folder for folder in library.parents if not folder.exists()]  # innermost first
    try:
        library.parent.mkdir(parents=True, exist_ok=True)
        write_layer.save(after, library, verify=verify)
    except Exception as exc:
        for folder in made:
            with contextlib.suppress(OSError):  # never made, or no longer empty
                folder.rmdir()
        if isinstance(exc, OSError) and not isinstance(exc, write_layer.WriteLayerError):
            raise _Refused("library_not_written", f"{library} cannot be written: {exc}; the library is unchanged") from exc
        raise


def _register(project: Path, library: Path, lib_ids: list[str], saved: bool) -> None:
    """Add the library to the project's table and read it back the way ``add_symbols`` resolves it."""
    from boardproof.toolsets import library as tables

    written = {"written": saved, "library": str(library)}
    state = f"{library.name} was written by this call" if saved else f"{library.name} already holds the symbols"
    try:
        result = tables._register_one(project, library, "sym", library.stem)
    except (write_layer.WriteLayerError, OSError) as exc:  # the library is on disk: never the plain "nothing was written"
        result = {"status": "error", "reason": str(exc)}
    if result.get("status") not in ("ok", "already_present"):
        raise _Refused("library_not_registered", f"{state}, but the project's sym-lib-table was not changed: {result.get('reason')}. Repeat the same call once that is solved", table_result=result, **written)
    found = symbol_libs.resolve_symbol_libraries(project / "x.kicad_sch", lib_ids)
    file = found.files.get(library.stem)
    if found.problems or file is None or file.resolve() != library.resolve():
        raise _Refused("library_not_registered", f"{state} and its table row is there, but {library.stem!r} does not resolve to it: {found.reason or file}", **written)


def _derive(project_dir: Any, symbols: Any, library_name: Any, library_dir: Any, dry_run: Any) -> dict:
    if not isinstance(dry_run, bool):
        raise _Refused("invalid_spec", "dry_run must be true or false")
    specs = _check_specs(symbols)
    project, library = _target(project_dir, library_name, library_dir)
    table = project / "sym-lib-table"
    with write_layer.path_lock([library, table]), tempfile.TemporaryDirectory(prefix="boardproof-derive-") as tmp:
        if not dry_run:
            write_layer.check_writable(library, table)
            write_layer.check_not_read_only(library, table)
        registered = _registration(project, library)
        digest = _sha(library)
        sources: dict[Path, tuple[Path, SExp]] = {}
        plans = [_plan(project, spec, Path(tmp), sources) for spec in specs]
        before, after, added = _merged(library, plans)
        _prove(plans, Path(tmp) / "proof")
        pad_checks = [_pad_check(project, plan["node"]) for plan in plans]
        lib_ids = [f"{library.stem}:{plan['name']}" for plan in plans]
        if not dry_run:
            if added:
                _save(library, before, after, added, digest)
            if not registered:
                _register(project, library, lib_ids, bool(added))
    rows = [
        {"lib_id": lib_id, "status": ("proposed" if dry_run and plan["status"] == "derived" else plan["status"]),
         "source": plan["lib_id"], "source_file": str(plan["source_file"]), "flattened_from": plan["extends"],
         "added_pins": plan["added_pins"], "pad_check": pads}
        for lib_id, plan, pads in zip(lib_ids, plans, pad_checks, strict=True)
    ]
    return {
        "status": "ok", "ok": True, "dry_run": dry_run, "written": bool(added) and not dry_run,
        "library": str(library), "nickname": library.stem, "registered": registered or not dry_run,
        "symbols": rows,
        "warnings": [{"lib_id": r["lib_id"], **r["pad_check"]} for r in rows if r["pad_check"]["status"] != "ok"],
    }


def derive_symbols(project_dir: str, symbols: list[dict], library_name: str = DEFAULT_LIBRARY, library_dir: str = "lib",
                   dry_run: bool = False) -> dict:
    """Derive symbols with extra hidden stacked pins into a project library (see the module doc)."""
    try:
        return _derive(project_dir, symbols, library_name, library_dir, dry_run)
    except SheetAuthoringError as exc:
        return refusal(exc)
    except kicad_cli.KicadCliError as exc:
        return refusal(_Refused("kicad_cli_failed", f"kicad-cli failed during the check, so nothing was written: {exc}"))
    except write_layer.WriteLayerError as exc:
        locked = write_layer.as_lock_refusal(exc)
        return locked if locked is not None else refusal(_Refused(exc.code, f"{exc}; nothing was written"))
