"""add_symbols, add_labels and replace_symbols embed a library symbol that extends another as KiCad does, or refuse it
(GitHub issue 607), with real kicad-cli. The judge is KiCad: no ``lib_symbol_mismatch`` in ERC, the pins in the netlist.

Project and helpers are those of ``tests/test_refresh_lib_symbols.py`` and ``tests/test_refresh_lib_symbols_drawing.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from kicad_tools.schematic.models.symbol import SymbolDef
from kicad_tools.sexp import SExp, parse_string

from boardproof import kicad_cli, lib_refresh, sheet_authoring, sheet_editing, symbol_libs, write_layer
from tests import test_refresh_lib_symbols as base
from tests import test_refresh_lib_symbols_drawing as drawing
from tests.test_refresh_lib_symbols import DUAL, OTHER, P1, P2, _bytes, _embedded, _kids, _mismatches, _part, _pin, _root, _symbol_node, _text, _tools
from tests.test_refresh_lib_symbols_drawing import BODY, FIELDS, FONT, INHERITED, _derived, _family, _field, _set_versioned_library, _variant

# the fixtures of the base module, used here by name
template, sheet = base.template, base.sheet
_kicad_cli_calls_fail_fast, _need_kicad_cli = base._kicad_cli_calls_fail_fast, base._need_kicad_cli

OLD, NEW = 20231120, 20251024


def _library(sch: Path, *symbols: str, version: int = OLD) -> None:
    _set_versioned_library(sch, version, _part(P1, P2), OTHER, DUAL, *symbols)


def _unchecked_library(sch: Path, monkeypatch, *symbols: str) -> None:
    """A library KiCad refuses as a whole: the write layer would not save it, so its load check is off for this one write."""
    with monkeypatch.context() as m:
        m.setattr(write_layer, "parse_check", lambda *a, **k: None)
        _library(sch, *symbols)


def _add(sch: Path, names: list[str], prefix: str = "X", y: float = 127, **kw) -> dict:
    return _tools()["add_symbols"](str(sch), [{"lib_id": f"parts:{n}", "x": 25.4 + 25.4 * i, "y": y, "ref": f"{prefix}{i + 1}", **kw} for i, n in enumerate(names)])


def _replace(sch: Path, name: str, ref: str = "W1", **kw) -> dict:
    return _tools()["replace_symbols"](str(sch), [{"reference": ref, "lib_id": f"parts:{name}"}], **kw)


def _netlist_pins(sch: Path, ref: str) -> set[str]:
    return {pin for nodes in sheet_editing.nets_from(sch).values() for r, pin in nodes if r == ref}


def _chains() -> tuple[list[str], dict[str, str]]:
    """``_family`` plus, per field, a chain of four levels that leaves it empty in every level but the root: the library
    symbols, and what each deepest symbol must show for its field."""
    symbols, want = list(_family()), {}
    for f in FIELDS:
        symbols += [_derived(f"Two{f}", f"No{f}", f), _derived(f"Three{f}", f"Two{f}", f)]
        want[f"Three{f}"] = f"base {f}" if f in INHERITED else ""
    return symbols, want


@pytest.mark.parametrize("version", [OLD, NEW])
def test_add_symbols_embeds_a_derived_symbol_as_kicad_does(sheet, version):
    symbols, want = _chains()
    _library(sheet, *symbols, version=version)
    names = [f"No{f}" for f in FIELDS] + ["Grandchild", *want]
    out = _add(sheet, names)
    assert out["status"] == "ok" and out["written"] is True, out
    assert _mismatches(sheet) == 0
    nets = sheet_editing.nets_from(sheet)
    for i, name in enumerate(names, start=1):
        entry = _embedded(sheet, f"parts:{name}")
        assert not _kids(entry, "extends") and {p for nodes in nets.values() for r, p in nodes if r == f"X{i}"} == {"1", "2"}, name
    for name, text in {**{f"No{f}": f"base {f}" for f in INHERITED}, "NoMPN": "", **want}.items():
        assert _field(_embedded(sheet, f"parts:{name}"), re.sub("^(No|Three)", "", name)) == text, name
    placed = {p.get_string(0): p.get_string(1) for p in _kids(_symbol_node(sheet, "X1"), "property")}
    assert placed["Footprint"] == "base Footprint" and placed["Datasheet"] == "own Datasheet"  # the placed symbol takes them over


def test_replace_symbols_embeds_a_derived_symbol_as_kicad_does(sheet):
    symbols, want = _chains()
    _library(sheet, *symbols)
    names = [f"No{f}" for f in FIELDS] + ["Grandchild", *want]
    assert _add(sheet, ["Part"] * len(names))["status"] == "ok"
    out = _tools()["replace_symbols"](str(sheet), [{"reference": f"X{i}", "lib_id": f"parts:{n}"} for i, n in enumerate(names, start=1)])
    assert out["ok"] is True and out["count"] == len(names), out
    assert _mismatches(sheet) == 0
    assert all(_netlist_pins(sheet, f"X{i}") == {"1", "2"} for i in (1, 7, len(names)))


def test_add_labels_embeds_a_derived_power_symbol_as_kicad_does(sheet):
    def power(name: str, more: str) -> str:
        return (f'(symbol "{name}" {more} (property "Reference" "#PWR" (at 0 0 0) {FONT}) (property "Value" "{name}" (at 0 0 0) {FONT}) '
                f'(property "Footprint" "" (at 0 0 0) {FONT}) (property "Datasheet" "" (at 0 0 0) {FONT})')

    pin = _pin("1", "RAIL", 0, 0, 90).replace("pin passive", "pin power_in")
    root = power("RAIL", "(power) (in_bom yes) (on_board yes)") + f' (property "Description" "a rail" (at 0 0 0) {FONT}) (symbol "RAIL_1_1" {pin}))'
    _library(sheet, root, power("RAIL2", '(extends "RAIL")') + f' (property "Description" "" (at 0 0 0) {FONT}))', power("RAIL3", '(extends "RAIL2")') + ")")
    out = _tools()["add_labels"](str(sheet), [{"kind": "power", "text": "parts:RAIL2", "x": 101.6, "y": 46.99}, {"kind": "power", "text": "parts:RAIL3", "x": 101.6, "y": 54.61}])
    assert out["status"] == "ok", out
    assert _mismatches(sheet) == 0
    nets = sheet_editing.nets_from(sheet)
    assert ("W1", "1") in nets["RAIL2"] and ("W1", "2") in nets["RAIL3"], nets


def test_units_body_styles_and_pin_display_are_the_roots(sheet):
    """Unit 2 of a grandchild draws and connects like unit 2 of the root under the same field texts."""
    one = _part(P1, P2)
    head, rest = DUAL.replace("Dual", "Two").split('(symbol "Two_0_1"')
    blocks = '(symbol "Two_0_1"' + rest[:-1]
    second = "".join(f'(symbol "Two_{u}_2" {_pin(n, "Z" + n, 0, 6.35, 270)} {BODY})' for u, n in ((1, "1"), (2, "3")))
    root = head.replace('"Value" "Two"', '"Value" "V"') + blocks + second + ")"
    child = [f'(symbol "{n}" (extends "{p}") (property "Reference" "U" (at 0 0 0) {FONT}) (property "Value" "V" (at 0 0 0) {FONT}))' for n, p in (("Kid", "Two"), ("Kidkid", "Kid"))]
    _set_versioned_library(sheet, 20241209, one, OTHER, DUAL, root, *child)
    drawn = {}
    for name in ("Two", "Kidkid"):
        out = _add(sheet, [name], prefix=name, unit=2)
        assert out["status"] == "ok", out
        ref = f"{name}1"
        assert _netlist_pins(sheet, ref) == {"3", "4"}
        entry = _embedded(sheet, f"parts:{name}")
        assert sorted(re.sub("^.*?_", "", b.get_string(0)) for b in _kids(entry, "symbol")) == ["0_1", "1_1", "1_2", "2_1", "2_2"]
        drawn[name] = lib_refresh._in_kicads_form([entry], lib_refresh._file_version(_root(sheet)))[0]
    assert _mismatches(sheet) == 0
    assert lib_refresh._differences(drawn["Two"], drawn["Kidkid"]) == ([], [])


# --------------------------------------------------------------------------- refused, nothing written

BAD_BLOCK = _family()[0].replace('"Base_0_1"', '"Base_A"')
REFUSED = {
    "missing_parent": ([_derived("Leaf", "Gone", "MPN")], "Leaf", "0 symbols named 'Gone'"),
    "missing_grandparent": ([_derived("Mid", "Gone", "MPN"), _derived("Leaf", "Mid", "MPN")], "Leaf", "0 symbols named 'Gone'"),
    "circle": ([_derived("Leaf", "Mid", "MPN"), _derived("Mid", "Leaf", "MPN")], "Leaf", "extends itself"),
    "itself": ([_derived("Leaf", "Leaf", "MPN")], "Leaf", "extends itself"),
    "parent_kicad_refuses": ([BAD_BLOCK, *_family()[1:]], "NoMPN", "Base_A"),
    "flag_lost_by_kicad": ([_family()[0].replace("(in_bom yes)", "(in_bom no)"), *_family()[1:]], "Grandchild", "more than one level"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_a_derived_symbol_that_cannot_be_flattened_is_refused_and_nothing_written(sheet, monkeypatch, case):
    symbols, name, why = REFUSED[case]
    _unchecked_library(sheet, monkeypatch, *symbols)
    before = _bytes(sheet)
    for out in (_add(sheet, [name]), _add(sheet, ["Part", name]),
                _replace(sheet, name), _replace(sheet, name, allow_connectivity_change=True)):
        assert out["ok"] is False and out["status"] == "incomplete" and why in out["reason"] and "nothing was written" in out["reason"], out
        assert out["lib_id"] == f"parts:{name}"
    assert _bytes(sheet) == before


def test_a_derived_symbol_the_sheets_version_cannot_hold_is_refused(sheet):
    """A pin named "~" in a new library: the older sheet reads any spelling of it as no name."""
    root = _family()[0].replace('(name "A"', '(name "~"')
    _library(sheet, root, _derived("Kid", "Base", "MPN"), version=NEW)
    older = _root(sheet)
    write_layer.set_number(older.find_children("version")[0], 0, OLD)
    write_layer.save(older, sheet)
    before = _bytes(sheet)
    for out in (_add(sheet, ["Kid"]), _replace(sheet, "Kid")):
        assert out["ok"] is False and "cannot hold" in out["reason"], out
    assert _bytes(sheet) == before


def test_a_copy_in_the_sheet_that_still_extends_another_symbol_is_not_used_again(sheet):
    """What add_symbols embedded over two levels before issue 607: KiCad gives such a part no pin."""
    _library(sheet, *_family())
    assert _add(sheet, ["Grandchild"])["status"] == "ok"
    root = _root(sheet)
    entry = next(e for e in _kids(_kids(root, "lib_symbols")[0], "symbol") if e.get_string(0) == "parts:Grandchild")
    entry.children[:] = [c for c in entry.children if c.is_atom or c.name != "symbol"]
    entry.children.insert(1, SExp.list("extends", write_layer.string("parts:Base")))
    write_layer.save(root, sheet)
    assert _netlist_pins(sheet, "X1") == set()
    before = _bytes(sheet)
    for out in (_add(sheet, ["Grandchild"], prefix="Y"), _replace(sheet, "Grandchild", allow_connectivity_change=True)):
        assert out["ok"] is False and "the sheet's copy of parts:Grandchild still extends another symbol" in out["reason"], out
    assert _bytes(sheet) == before
    # the way out that the reason names
    refresh = _tools()["refresh_lib_symbols"]
    out = refresh(str(sheet), lib_ids=["parts:Grandchild"])
    assert out["ok"] is False and out["code"] == "erc_changed" and _bytes(sheet) == before, out
    out = refresh(str(sheet), lib_ids=["parts:Grandchild"], allow_connectivity_change=True)
    assert out["ok"] is True and out["refreshed"][0]["differs"] == ["extends"], out
    assert [p["pin"] for p in out["refreshed"][0]["symbols"][0]["pins_added"]] == ["1", "2"]
    assert _add(sheet, ["Grandchild"], prefix="Y", y=152.4)["status"] == "ok"
    assert _netlist_pins(sheet, "X1") == _netlist_pins(sheet, "Y1") == {"1", "2"} and _mismatches(sheet) == 0


# --------------------------------------------------------------------------- the plain copy is missing: lib_name only


def _drop_plain(sch: Path, name: str) -> None:
    root = _root(sch)
    table = _kids(root, "lib_symbols")[0]
    table.children[:] = [e for e in table.children if e.get_string(0) != name]
    write_layer.save(root, sch)


def test_a_symbol_the_sheet_uses_only_through_lib_name_is_loaded_from_the_library(sheet):
    _variant(sheet, _part(P1, P2), "U1", "Part_1")
    _variant(sheet, _part(P1, P2), "U2", "Part_2")
    _drop_plain(sheet, "parts:Part")
    out = _add(sheet, ["Part"])
    assert out["status"] == "ok", out
    assert _netlist_pins(sheet, "X1") == {"1", "2"} and _mismatches(sheet) == 0


def test_an_installed_symbol_the_sheet_uses_only_through_lib_name_is_loaded_from_the_library(sheet):
    """kicad_tools finds this lib_id in the installed libraries when it loads the sheet, and took it for one the sheet embeds."""
    lib_id = "Amplifier_Current:INA281A2"
    assert _tools()["add_symbols"](str(sheet), [{"lib_id": lib_id, "x": 50.8, "y": 127, "ref": "X1"}])["status"] == "ok"
    root = _root(sheet)
    entry = next(e for e in _kids(_kids(root, "lib_symbols")[0], "symbol") if e.get_string(0) == lib_id)
    entry.children[:] = lib_refresh._renamed(entry, "INA_1").children
    node = next(s for s in _kids(root, "symbol") if sheet_editing._ref(s) == "X1")
    node.children.insert(0, SExp.list("lib_name", write_layer.string("INA_1")))
    write_layer.save(root, sheet)
    assert _tools()["add_symbols"](str(sheet), [{"lib_id": lib_id, "x": 101.6, "y": 127, "ref": "X2"}])["status"] == "ok"
    assert _netlist_pins(sheet, "X1") == _netlist_pins(sheet, "X2") == {"1", "2", "3", "4", "5"} and _mismatches(sheet) == 0


def test_a_sheet_in_a_subfolder_and_a_name_that_ends_like_a_drawing_block(sheet):
    tools = _tools()
    (sheet.parent / "sub").mkdir()
    assert tools["create_sheets"](str(sheet), [{"file": "sub/child.kicad_sch"}])["status"] == "ok"
    placed = tools["add_sheet_symbols"](str(sheet), [{"file": "sub/child.kicad_sch", "name": "Child", "x": 101.6, "y": 101.6, "width": 25.4, "height": 25.4,
                                                      "pins": [{"name": "IN", "direction": "input"}]}])
    assert placed["status"] == "ok", placed
    child = sheet.parent / "sub" / "child.kicad_sch"
    _library(sheet, *_family(), _derived("Kid_3_4", "NoFootprint", "Footprint"))
    for out in (_add(child, ["Grandchild", "Kid_3_4"], prefix="Y"), _add(sheet, ["Kid_3_4"])):
        assert out["status"] == "ok", out
    assert _replace(child, "Kid_3_4", ref="Y1")["ok"] is True
    assert all(_netlist_pins(sheet, ref) == {"1", "2"} for ref in ("X1", "Y1", "Y2")) and _mismatches(sheet) == 0


@pytest.mark.parametrize("name", ["Other", "NoMPN"])
def test_a_symbol_whose_copy_no_placed_symbol_uses_can_be_placed_again(sheet, name):
    """delete_symbols leaves the copy in the sheet, and kicad_tools knows only copies that a placed symbol uses."""
    _library(sheet, *_family())
    if name != "Other":
        assert _add(sheet, [name], prefix="Z")["status"] == "ok"
    refs = ["W1"] if name == "Other" else ["Z1"]
    assert _tools()["delete_symbols"](str(sheet), [{"references": refs}])["ok"] is True
    assert _embedded(sheet, f"parts:{name}")
    out = _add(sheet, [name])
    assert out["status"] == "ok", out
    assert _netlist_pins(sheet, "X1") == {"1", "2"} and _mismatches(sheet) == 0


def test_a_project_power_symbol_can_be_placed_a_second_time(sheet):
    pin = _pin("1", "RAIL", 0, 0, 90).replace("pin passive", "pin power_in")
    _library(sheet, f'(symbol "RAIL" (power) (in_bom yes) (on_board yes) (property "Reference" "#PWR" (at 0 0 0) {FONT}) (property "Value" "RAIL" (at 0 0 0) {FONT}) (symbol "RAIL_1_1" {pin}))')
    for y in (46.99, 54.61):
        out = _tools()["add_labels"](str(sheet), [{"kind": "power", "text": "parts:RAIL", "x": 101.6, "y": y}])
        assert out["status"] == "ok", out
    assert {("W1", "1"), ("W1", "2")} <= sheet_editing.nets_from(sheet)["RAIL"]


def test_a_name_kicad_spells_differently_is_found_after_its_rewrite(sheet):
    _library(sheet, *_family(), _derived("K{slash}x", "Base", "MPN"), _derived("R{slash}x", "K{slash}x", "Datasheet"))
    out = _add(sheet, ["K{slash}x", "R{slash}x"])
    assert out["status"] == "ok", out
    assert _replace(sheet, "R{slash}x")["ok"] is True
    assert all(_netlist_pins(sheet, ref) == {"1", "2"} for ref in ("X1", "X2", "W1")) and _mismatches(sheet) == 0


def test_an_empty_extends_is_no_parent(sheet):
    """KiCad drops the token and the symbol keeps its own pins."""
    own = _part(P1, P2).replace("Part", "Alone").replace('(symbol "Alone" ', '(symbol "Alone" (extends "") ', 1)
    _library(sheet, own)
    for prefix, y in (("X", 127), ("Y", 152.4)):
        out = _add(sheet, ["Alone"], prefix=prefix, y=y)
        assert out["status"] == "ok", out
    assert _replace(sheet, "Alone")["ok"] is True
    assert not _kids(_embedded(sheet, "parts:Alone"), "extends")
    # a copy embedded before issue 607 holds the bare nickname, and KiCad reads its pins all the same
    node = SymbolDef.from_library("parts:Alone", lib_paths=[sheet.parent / "lib"]).to_sexp_nodes()[0]
    assert _text(_kids(node, "extends")[0]) == '(extends "parts:")'
    root = _root(sheet)
    table = _kids(root, "lib_symbols")[0]
    table.children[table.children.index(next(e for e in table.children if e.get_string(0) == "parts:Alone"))] = node
    write_layer.save(root, sheet)
    assert _netlist_pins(sheet, "X1") == {"1", "2"}
    assert _add(sheet, ["Alone"], prefix="Z", y=177.8)["status"] == "ok" and _netlist_pins(sheet, "Z1") == {"1", "2"}
    assert all(_netlist_pins(sheet, ref) == {"1", "2"} for ref in ("X1", "Y1", "W1")) and _mismatches(sheet) == 0


ODD_EXTENDS = {"no_value": "(extends)", "two": '(extends "") (extends "7805")', "unquoted": "(extends 7805)", "two_values": '(extends "7805" "Base")'}


@pytest.mark.parametrize("odd", ODD_EXTENDS)
@pytest.mark.parametrize("level", ["itself", "its_parent"])
def test_an_extends_that_is_not_one_text_is_refused(sheet, monkeypatch, odd, level):
    kid = _derived("Kid", "7805", "MPN").replace('(extends "7805")', ODD_EXTENDS[odd])
    _unchecked_library(sheet, monkeypatch, _family()[0], _family()[0].replace("Base", "7805"), kid, _derived("Grandkid", "Kid", "MPN"))
    name = "Kid" if level == "itself" else "Grandkid"
    before = _bytes(sheet)
    for out in (_add(sheet, [name]), _replace(sheet, name, allow_connectivity_change=True)):
        assert out["ok"] is False and "extends token" in out["reason"] and "nothing was written" in out["reason"], out
        assert out["code"] == "library_symbol_unproven", out
    assert _bytes(sheet) == before


def test_a_parents_name_without_quotes_is_read_as_kicad_reads_it(sheet):
    _library(sheet, *_family(), _derived("Kid", "Base", "MPN").replace('(extends "Base")', "(extends Base)"))
    assert "(extends Base)" in (sheet.parent / "lib" / "parts.kicad_sym").read_text(encoding="utf-8")
    assert _add(sheet, ["Kid"])["status"] == "ok"
    assert _netlist_pins(sheet, "X1") == {"1", "2"} and _mismatches(sheet) == 0


def test_a_copy_in_the_sheet_with_an_odd_extends_is_not_used(sheet):
    _library(sheet, *_family())
    assert _add(sheet, ["Grandchild"])["status"] == "ok"
    root = _root(sheet)
    entry = next(e for e in _kids(_kids(root, "lib_symbols")[0], "symbol") if e.get_string(0) == "parts:Grandchild")
    entry.children[1:1] = [SExp.list("extends", write_layer.string("")), SExp.list("extends", write_layer.string("parts:Base"))]
    with pytest.raises(sheet_authoring.SheetAuthoringError, match="extends token"):
        symbol_libs.require_whole_copy(entry, "parts:Grandchild")
    write_layer.save(root, sheet)
    before = _bytes(sheet)
    for out in (_add(sheet, ["Grandchild"], prefix="Y"), _replace(sheet, "Grandchild", allow_connectivity_change=True)):
        assert out["ok"] is False and "extends token" in out["reason"], out
    out = _tools()["refresh_lib_symbols"](str(sheet))
    assert out["ok"] is True and [u["library_symbol"] for u in out["undecided"]] == ["parts:Grandchild"] and "extends token" in out["undecided"][0]["reason"], out
    assert _bytes(sheet) == before


def test_one_symbol_kicad_refuses_does_not_take_the_others_with_it(sheet, monkeypatch):
    """They share one kicad-cli run; when it fails each is tried on its own."""
    _library(sheet, *_family(), _family()[0].replace("Base", "Bad"), _derived("Kid", "Bad", "MPN"))
    assert _add(sheet, ["NoMPN", "Kid"])["status"] == "ok"
    bad = _family("0.9")[0].replace("Base", "Bad").replace("pin passive", "pin nonsense")
    _unchecked_library(sheet, monkeypatch, *_family("0.9"), bad, _derived("Kid", "Bad", "MPN"))
    out = _tools()["refresh_lib_symbols"](str(sheet), dry_run=True)
    assert "parts:NoMPN" in [r["library_symbol"] for r in out["would_refresh"]], out
    assert [u["library_symbol"] for u in out["undecided"]] == ["parts:Kid"]


# --------------------------------------------------------------------------- the installed libraries


@pytest.mark.parametrize("global_table", [True, False])
def test_an_installed_symbol_over_two_levels_has_its_pins(sheet, monkeypatch, global_table):
    """With a row in the user's global sym-lib-table, and without one (kicad_tools then hands over its registry's text)."""
    table = sheet.parent / "global" / "sym-lib-table"
    row = SExp.list("lib", *(SExp.list(k, write_layer.string(v)) for k, v in (("name", "Amplifier_Current"), ("type", "KiCad"), ("uri", "${KICAD10_SYMBOL_DIR}/Amplifier_Current.kicad_sym"))))
    table.parent.mkdir()
    write_layer.save_bytes(write_layer.serialise(SExp.list("sym_lib_table", row)).encode(), table, verify=lambda temp: None)
    monkeypatch.setattr(symbol_libs, "_global_tables", lambda: [table] if global_table else [])
    out = _tools()["add_symbols"](str(sheet), [{"lib_id": "Amplifier_Current:INA281A2", "x": 50.8, "y": 127, "ref": "X1"}])
    assert out["status"] == "ok", out
    assert _netlist_pins(sheet, "X1") == {"1", "2", "3", "4", "5"} and _mismatches(sheet) == 0


@pytest.mark.parametrize("global_table", [True, False])
def test_a_symbol_that_extends_nothing_is_embedded_as_before_and_costs_no_kicad_run(sheet, monkeypatch, global_table):
    """The oracle is the loader's own node, which was embedded before issue 607. The sheet is of KiCad 10's version, which knows
    every token of it; what an older sheet gets is in tests/test_symbol_version.py (issue 673)."""
    def fails(*args):
        raise AssertionError("a plain symbol needs no rewrite")

    root = _root(sheet)
    write_layer.set_number(root.find_children("version")[0], 0, 20260306)
    write_layer.save(root, sheet)
    monkeypatch.setattr(lib_refresh, "_upgraded", fails)
    if not global_table:
        monkeypatch.setattr(symbol_libs, "_global_tables", list)
    ids = ["Device:C", "Device:LED", "Amplifier_Operational:LM324", "Connector_Generic:Conn_02x05_Odd_Even", "74xx:74HC00", "Transistor_FET:BSS138"]
    folder = symbol_libs.kicad_symbol_dirs()[0]
    want = {i: SymbolDef.from_library(i, lib_paths=[folder]) for i in ids}
    plain = [i for i in ids if want[i]._parent_node is None]
    assert len(plain) >= 3
    out = _tools()["add_symbols"](str(sheet), [{"lib_id": n, "x": 50.8 * (i + 1), "y": 127, "ref": f"X{i + 1}"} for i, n in enumerate(plain)])
    assert out["status"] == "ok", out
    for lib_id in plain:
        assert _text(_embedded(sheet, lib_id)) == _text(parse_string(write_layer.serialise(want[lib_id].to_sexp_nodes()[0])))


def test_a_plain_symbol_whose_name_ends_like_a_drawing_block_has_its_pins(sheet):
    """kicad_tools embedded it without the nickname: refused with a wrong reason, and ``ok`` for a reference with #."""
    name = "Plain_1_2"
    _library(sheet, _part(P1, P2).replace("Part", name))
    out = _tools()["add_symbols"](str(sheet), [{"lib_id": "Connector:Raspberry_Pi_2_3", "x": 101.6, "y": 152.4, "ref": "J1"}, {"lib_id": f"parts:{name}", "x": 25.4, "y": 127, "ref": "#PWR09"}])
    assert out["status"] == "ok", out
    assert _kids(_embedded(sheet, f"parts:{name}"), "symbol") and len(_netlist_pins(sheet, "J1")) == 40
    assert _replace(sheet, name, allow_connectivity_change=True)["ok"] is True
    assert _netlist_pins(sheet, "W1") == {"1", "2"} and _mismatches(sheet) == 0


def test_a_power_label_and_a_refresh_with_such_a_name(sheet):
    """Issue 609: the other two tools that embed a library symbol."""
    pin = _pin("1", "RAIL", 0, 0, 90).replace("pin passive", "pin power_in")
    rail = (f'(symbol "RAIL_3_3" (power) (in_bom yes) (on_board yes) (property "Reference" "#PWR" (at 0 0 0) {FONT}) '
            f'(property "Value" "RAIL_3_3" (at 0 0 0) {FONT}) (symbol "RAIL_3_3_1_1" {pin}))')
    plain = _part(P1, P2).replace("Part", "Plain_1_2")
    _library(sheet, plain, rail)
    assert _add(sheet, ["Plain_1_2"])["status"] == "ok"
    out = _tools()["add_labels"](str(sheet), [{"kind": "power", "text": "parts:RAIL_3_3", "x": 101.6, "y": 46.99}])
    assert out["status"] == "ok" and ("W1", "1") in sheet_editing.nets_from(sheet)["RAIL_3_3"], out
    refresh = _tools()["refresh_lib_symbols"]
    assert refresh(str(sheet))["count"] == 0 and _mismatches(sheet) == 0
    _library(sheet, plain.replace("(length 1.27)", "(length 0.9)"), rail)
    out = refresh(str(sheet))
    assert out["ok"] is True and [r["library_symbol"] for r in out["refreshed"]] == ["parts:Plain_1_2"], out
    assert _netlist_pins(sheet, "X1") == {"1", "2"} and _mismatches(sheet) == 0


# --------------------------------------------------------------------------- the self-checks


@pytest.mark.parametrize("tool", ["add_symbols", "add_labels"])
def test_a_copy_that_is_written_differently_from_the_proven_one_is_refused(sheet, monkeypatch, tool):
    _library(sheet, *_family())
    real = symbol_libs._proven_definition

    def loses_a_name(lib_id, node):
        other = parse_string(_text(node))
        write_layer.set_string(_kids(other, "property")[2], 1, "lost")
        return real(lib_id, other)

    monkeypatch.setattr(symbol_libs, "_proven_definition", loses_a_name)
    before = _bytes(sheet)
    out = _add(sheet, ["Grandchild"]) if tool == "add_symbols" else _tools()["add_labels"](str(sheet), [{"kind": "power", "text": "parts:Grandchild", "x": 50.8, "y": 127}])
    assert out["ok"] is False and out["code"] == "write_not_verified" and "embedded_is_the_proven_copy" in out["reason"], out
    assert _bytes(sheet) == before


def test_kicad_cli_that_fails_refuses_a_derived_symbol(sheet, monkeypatch):
    _library(sheet, *_family())

    def fails(symbols, version):
        raise kicad_cli.KicadCliError("does not run")

    monkeypatch.setattr(lib_refresh, "_upgraded", fails)
    before = _bytes(sheet)
    for out in (_add(sheet, ["Grandchild"]), _replace(sheet, "Grandchild")):
        assert out["ok"] is False and out["code"] == "kicad_cli_failed", out
    assert _bytes(sheet) == before


def test_the_copy_keeps_the_library_files_text_where_kicad_reads_it_alike(sheet):
    """No token of a newer KiCad gets into an older sheet without need."""
    _library(sheet, *_family())
    assert _add(sheet, ["Grandchild"])["status"] == "ok"
    names = {c.name for c in _embedded(sheet, "parts:Grandchild").children if not c.is_atom}
    assert "in_pos_files" not in names and drawing._same_but_name(_kids(_embedded(sheet, "parts:Grandchild"), "symbol")[0], "Grandchild_0_1",
                                                                  _kids(parse_string(_family()[0]), "symbol")[0])
