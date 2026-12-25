"""refresh_lib_symbols sees every change the sheet draws or connects, addresses ``lib_name`` copies, and never calls an
unread difference unchanged (GitHub issue 581), with real kicad-cli.

Project, helpers and the write layer route are those of ``tests/test_refresh_lib_symbols.py``: U1 and U2 of parts:Part (pin 1
of both on net NETA), W1 of parts:Other, D1 of parts:Dual, R1 of Device:R. ``_embed`` puts a given copy into the sheet, so
that the sheet and the library differ in exactly the edit under test.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import kicad_cli, lib_refresh, sheet_editing, write_layer
from tests import test_refresh_lib_symbols as base
from tests.test_refresh_lib_symbols import (
    DUAL,
    OTHER,
    P1,
    P2,
    _bytes,
    _kids,
    _mismatches,
    _part,
    _pin,
    _project,
    _refresh,
    _root,
    _set_library,
    _symbol_node,
    _text,
    _tools,
)

# the fixtures of the base module, used here by name
template, sheet = base.template, base.sheet
_kicad_cli_calls_fail_fast, _need_kicad_cli = base._kicad_cli_calls_fail_fast, base._need_kicad_cli

FONT = "(effects (font (size 1.27 1.27)))"
BODY = "(rectangle (start -1.016 -2.54) (end 1.016 2.54) (stroke (width 0.254) (type default)) (fill (type none)))"
HEAD = "(pin_numbers hide) (pin_names (offset 0))"
SHOWN = _part(P1, P2).replace(HEAD, "(pin_names (offset 0))")  # pin numbers and pin names are drawn


def _embed(sch: Path, symbol: str, name: str = "parts:Part") -> None:
    """The sheet's copy ``name`` becomes ``symbol``, through the write layer."""
    root = _root(sch)
    table = _kids(root, "lib_symbols")[0]
    old = next(e for e in _kids(table, "symbol") if e.get_string(0) == name)
    table.children[table.children.index(old)] = lib_refresh._renamed(parse_string(symbol), name)
    write_layer.save(root, sch)


def _variant(sch: Path, symbol: str, ref: str = "U1", name: str = "Part_1") -> None:
    """``ref`` uses the copy ``name`` of its lib_id through ``lib_name``, as KiCad writes it."""
    root = _root(sch)
    _kids(root, "lib_symbols")[0].children.append(lib_refresh._renamed(parse_string(symbol), name))
    node = next(s for s in _kids(root, "symbol") if sheet_editing._ref(s) == ref)
    node.children.insert(node.children.index(node.find_children("lib_id")[0]), SExp.list("lib_name", write_layer.string(name)))
    write_layer.save(root, sch)


def _nets(sch: Path) -> dict:
    return sheet_editing.nets_from(sch)


def _same_but_name(embedded: SExp, name: str, library: SExp) -> bool:
    return _text(embedded) == _text(lib_refresh._renamed(library, name))


# --------------------------------------------------------------------------- point 1: what ERC does not report


def test_the_two_spellings_of_the_same_visibility_are_no_change(sheet):
    _embed(sheet, SHOWN.replace("(pin_names (offset 0))", "(pin_numbers (hide yes)) (pin_names (offset 0) (hide yes))"))
    _set_library(_project(sheet), SHOWN.replace("(pin_names (offset 0))", "(pin_numbers hide) (pin_names (offset 0) hide)"), OTHER, DUAL)
    before = _bytes(sheet)
    out = _refresh(sheet)
    assert out["ok"] is True and out["written"] is False and "parts:Part" in out["unchanged"] and out["undecided"] == [], out
    assert _bytes(sheet) == before


def test_a_token_nobody_listed_counts_as_a_difference():
    old, new = parse_string('(symbol "S0" (in_bom yes))'), parse_string('(symbol "S0" (in_bom no) (token_of_a_later_kicad 1))')
    assert lib_refresh._differences(old, new) == (["token_of_a_later_kicad"], ["in_bom"])
    unit = parse_string('(symbol "S0" (symbol "S0_2_1"))'), parse_string('(symbol "S0")')
    assert lib_refresh._differences(*unit) == (["unit 2 style 1"], [])


def test_a_copy_kicad_cannot_compare_is_undecided_and_never_unchanged(sheet, monkeypatch):
    """kicad-cli refuses the scratch library of one symbol: that one is undecided with the reason, the others are still judged."""
    real = lib_refresh._upgraded

    def refuses_part(symbols, version):
        return "KiCad does not take it" if any('"A"' in _text(s) for s in symbols) else real(symbols, version)  # pin name A: Part, Dual

    monkeypatch.setattr(lib_refresh, "_upgraded", refuses_part)
    before = _bytes(sheet)
    out = _refresh(sheet)
    assert out["ok"] is True and out["written"] is False, out
    assert set(out["unchanged"]) == {"parts:Other", "Device:R", "parts:Dual"} - {u["library_symbol"] for u in out["undecided"]}
    assert "parts:Part" in {u["library_symbol"] for u in out["undecided"]} and "parts:Other" in out["unchanged"]
    assert all(u["reason"] == "KiCad does not take it" for u in out["undecided"]) and "undecided" in out["note"]
    assert _bytes(sheet) == before


def test_without_a_working_comparison_nothing_is_called_unchanged(sheet, monkeypatch):
    def fails(symbols, version):
        raise kicad_cli.KicadCliError("timed out")

    monkeypatch.setattr(lib_refresh, "_upgraded", fails)
    out = _refresh(sheet)
    assert out["ok"] is True and out["unchanged"] == [] and len(out["undecided"]) == 4, out


def test_a_copy_that_would_not_draw_as_the_library_file_is_refused(sheet, monkeypatch):
    """The self-check of the drawing: what lands in the tree has other pin number visibility than the library file."""
    _embed(sheet, SHOWN)
    _set_library(_project(sheet), SHOWN.replace("(length 1.27)", "(length 0.9)"), OTHER, DUAL)
    real = lib_refresh._judge

    def corrupt(*args):
        judged = real(*args)
        judged["parts:Part"].entry.children.insert(1, SExp.list("pin_numbers", write_layer.symbol("hide")))
        return judged

    monkeypatch.setattr(lib_refresh, "_judge", corrupt)
    before = _bytes(sheet)
    out = _tools()["refresh_lib_symbols"](str(sheet))
    assert out["ok"] is False and out["code"] == "write_not_verified" and out["check"] == "embedded_draws_as_library", out
    assert "pin_numbers" in out["reason"] and _bytes(sheet) == before


# --------------------------------------------------------------------------- the file version decides what a text means


def _set_versioned_library(sch: Path, version: int, *symbols: str) -> None:
    text = base._lib_text(*symbols).replace("(version 20231120)", f"(version {version})")
    write_layer.save(parse_string(text), _project(sch) / "lib" / "parts.kicad_sym")


# --------------------------------------------------------------------------- symbols that extend another

INHERITED = ["Footprint", "Datasheet", "Description", "ki_keywords", "ki_fp_filters"]  # left empty, KiCad takes the parent's text
FIELDS = [*INHERITED, "MPN"]


def _derived(name: str, parent: str, empty: str) -> str:
    fields = "".join(f'(property "{f}" "{"" if f == empty else "own " + f}" (at 0 0 0) {FONT})' for f in FIELDS)
    return f'(symbol "{name}" (extends "{parent}") (property "Reference" "U" (at 0 0 0) {FONT}) (property "Value" "{name}" (at 0 0 0) {FONT}) {fields})'


def _family(length: str = "1.27") -> list[str]:
    """Base with every field filled, one child per field that leaves it empty, and a child of a child."""
    start = SHOWN.index('(property "Footprint"')
    filled = "".join(f'(property "{f}" "base {f}" (at 0 0 0) {FONT})' for f in FIELDS)
    parent = (SHOWN[:start] + filled + SHOWN[SHOWN.index('(symbol "Part_0_1"'):]).replace("Part", "Base").replace("(length 1.27)", f"(length {length})")
    return [parent, *(_derived(f"No{f}", "Base", f) for f in FIELDS), _derived("Grandchild", "NoMPN", "Datasheet")]


def _field(entry: SExp, name: str) -> str:
    return next(p.get_string(1) for p in _kids(entry, "property") if p.get_string(0) == name)


def test_a_derived_symbol_whose_flattening_is_not_proven_is_undecided(sheet):
    """symbol_derive refuses to flatten over two levels when the root has a flag such as in_bom changed."""
    family = [_family()[0].replace("(in_bom yes)", "(in_bom no)"), *_family()[1:]]
    _set_library(_project(sheet), _part(P1, P2), OTHER, DUAL, *_family())
    assert _tools()["add_symbols"](str(sheet), [{"lib_id": "parts:Grandchild", "x": 25.4, "y": 127, "ref": "X1"}])["status"] == "ok"
    _set_library(_project(sheet), _part(P1, P2), OTHER, DUAL, *family)
    _embed(sheet, family[0].replace("Base", "Grandchild"), "parts:Grandchild")
    out = _refresh(sheet, lib_ids=["parts:Grandchild"])
    assert out["ok"] is True and out["written"] is False and out["unchanged"] == [], out
    assert [u["library_symbol"] for u in out["undecided"]] == ["parts:Grandchild"] and "more than one level" in out["undecided"][0]["reason"]


# --------------------------------------------------------------------------- library fields that are drawn


def test_a_lib_name_copy_that_differs_in_a_field_says_so(sheet):
    _variant(sheet, _part(P1, P2).replace('"Footprint" ""', '"Footprint" "a:b"'))
    out = _refresh(sheet)
    assert [(u["reference"], u["differs"], u["not_drawn_differs"]) for u in out["lib_name_symbols_left"]] == [("U1", ["field Footprint"], [])], out


def test_a_lib_name_copy_that_differs_only_in_a_flag_says_so(sheet):
    _variant(sheet, _part(P1, P2).replace("(in_bom yes)", "(in_bom no)"))
    out = _refresh(sheet)
    assert [(u["reference"], u["differs"], u["not_drawn_differs"]) for u in out["lib_name_symbols_left"]] == [("U1", [], ["in_bom"])], out


def test_in_a_symbol_that_draws_a_variable_every_node_counts():
    def symbol(flag: str, text: str) -> SExp:
        return parse_string(f'(symbol "S0" (in_bom {flag}) (symbol "S0_0_1" (text "{text}" (at 0 0 0))))')

    assert lib_refresh._differences(symbol("yes", "${X}"), symbol("no", "${X}")) == (["in_bom"], [])
    assert lib_refresh._differences(symbol("yes", "X"), symbol("no", "X")) == ([], ["in_bom"])


def test_a_long_list_says_that_it_is_cut():
    many = [str(i) for i in range(lib_refresh.MAX_LISTED + 3)]
    assert lib_refresh._listed(many)[-1] == "... and 3 more" and lib_refresh._listed(many[:3]) == many[:3]


# --------------------------------------------------------------------------- the rest of the drawing


def test_a_power_pin_that_becomes_hidden_joins_a_net_by_its_name_and_is_refused(sheet, monkeypatch):
    """ERC's lib_symbol_mismatch is silent for a hidden pin, yet hiding a power input connects it to the net of its name: the
    netlist comparison (alone, the ERC census held equal) refuses the refresh."""
    monkeypatch.setattr(lib_refresh, "_erc", lambda *a: (Counter(), [], set()))
    shown = SHOWN.replace("(pin passive line (at 0 -3.81 90) (length 1.27)", "(pin power_in line (at 0 -3.81 90) (length 1.27)")
    assert shown != SHOWN
    _embed(sheet, shown)
    _set_library(_project(sheet), shown.replace("(pin power_in line (at 0 -3.81 90) (length 1.27)", "(pin power_in line (at 0 -3.81 90) (length 1.27) hide"), OTHER, DUAL)
    before = _bytes(sheet)
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is False and out["code"] == "connectivity_changed" and _bytes(sheet) == before, out


# --------------------------------------------------------------------------- point 2: lib_name copies


BIG = BODY.replace("2.54", "2.6")


def test_without_lib_ids_a_lib_name_copy_is_left_alone_and_listed_with_what_differs(sheet):
    _variant(sheet, _part(P1, P2).replace(BODY, BIG))
    before = _bytes(sheet)
    out = _refresh(sheet)
    assert out["ok"] is True and out["written"] is False and "Part_1" not in out["unchanged"], out
    assert [(u["reference"], u["lib_name"], u["differs"]) for u in out["lib_name_symbols_left"]] == [("U1", "Part_1", ["rectangle (unit 0 style 1)"])]
    assert "lib_name_symbols_left" in out["note"] and _bytes(sheet) == before


def test_the_netlist_comparison_alone_refuses_a_lib_name_copy_whose_wired_pin_moves(sheet, monkeypatch):
    monkeypatch.setattr(lib_refresh, "_erc", lambda *a: (Counter(), [], set()))
    _variant(sheet, _part(P1, P2))
    _set_library(_project(sheet), _part(_pin("1", "A", 0, 5.08, 270), P2), OTHER, DUAL)
    before = _bytes(sheet)
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is False and out["code"] == "connectivity_changed" and _bytes(sheet) == before, out


def _drop_entry_of_u2(sch: Path) -> None:
    assert _tools()["replace_symbols"](str(sch), [{"reference": "U2", "lib_id": "parts:Other"}])["ok"] is True


def test_a_pin_the_library_lost_refuses_a_lib_name_copy_too(sheet):
    _variant(sheet, _part(P1, P2))
    _drop_entry_of_u2(sheet)
    _set_library(_project(sheet), _part(P1), OTHER, DUAL)
    before = _bytes(sheet)
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is False and out["code"] == "pins_removed", out
    assert [(p["reference"], p["pin"], p["library_symbol"]) for p in out["removed_pins"]] == [("U1", "2", "parts:Part")] and _bytes(sheet) == before


# --------------------------------------------------------------------------- point 3: replace_symbols with the same lib_id


def test_replace_symbols_moves_a_lib_name_symbol_to_the_plain_library_symbol(sheet):
    _variant(sheet, _part(P1, P2).replace(BODY, BIG))
    nets = _nets(sheet)
    out = _tools()["replace_symbols"](str(sheet), [{"reference": "U1", "lib_id": "parts:Part"}])
    assert out["ok"] is True and out["written"] is True, out
    assert out["dropped_library_symbols"] == ["Part_1"] and out["replaced"][0]["library_symbol"] == "reused"
    u1 = _symbol_node(sheet, "U1")
    assert u1.find_children("lib_name") == [] and u1.find_children("lib_id")[0].get_string(0) == "parts:Part"
    assert _nets(sheet) == nets and _mismatches(sheet) == 0


def test_replace_symbols_adds_the_library_symbol_when_only_the_lib_name_copy_is_embedded(sheet):
    _variant(sheet, _part(P1, P2).replace(BODY, BIG))
    _drop_entry_of_u2(sheet)
    out = _tools()["replace_symbols"](str(sheet), [{"reference": "U1", "lib_id": "parts:Part"}])
    assert out["ok"] is True and out["replaced"][0]["library_symbol"] == "added" and out["dropped_library_symbols"] == ["Part_1"], out
    assert _mismatches(sheet) == 0


@pytest.mark.parametrize("own_name", [False, True])
def test_replace_symbols_still_refuses_a_symbol_that_uses_the_plain_copy_and_names_the_way(sheet, own_name):
    if own_name:  # a lib_name that only repeats the lib_id
        root = _root(sheet)
        u1 = next(s for s in _kids(root, "symbol") if sheet_editing._ref(s) == "U1")
        u1.children.insert(0, SExp.list("lib_name", write_layer.string("parts:Part")))
        write_layer.save(root, sheet)
    before = _bytes(sheet)
    out = _tools()["replace_symbols"](str(sheet), [{"reference": "U1", "lib_id": "parts:Part"}])
    assert out["ok"] is False and out["code"] == "same_lib_id" and "refresh_lib_symbols" in out["reason"], out
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- tool text


def test_the_tool_texts_name_what_is_compared_and_the_new_results():
    tools = _tools()
    doc = " ".join(tools["refresh_lib_symbols"].__doc__.split())
    for phrase in ("visibility of pin numbers and names", "undecided", "not_drawn_differences", "embedded_as", "differs", "lib_name", "shared_library_symbol", "alternates_lost"):
        assert phrase in doc, phrase
    assert "same_lib_id" in tools["replace_symbols"].__doc__
