"""refresh_lib_symbols sees every change the sheet draws or connects, addresses ``lib_name`` copies, and never calls an
unread difference unchanged (GitHub issue 581), with real kicad-cli.

Project, helpers and the write layer route are those of ``tests/test_refresh_lib_symbols.py``: U1 and U2 of parts:Part (pin 1
of both on net NETA), W1 of parts:Other, D1 of parts:Dual, R1 of Device:R. ``_embed`` puts a given copy into the sheet, so
that the sheet and the library differ in exactly the edit under test.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import lib_refresh, sheet_editing, write_layer
from tests import test_refresh_lib_symbols as base
from tests.test_refresh_lib_symbols import (
    DUAL,
    OTHER,
    P1,
    P2,
    _bytes,
    _kids,
    _part,
    _project,
    _refresh,
    _root,
    _set_library,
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


def test_a_token_nobody_listed_counts_as_a_difference():
    old, new = parse_string('(symbol "S0" (in_bom yes))'), parse_string('(symbol "S0" (in_bom no) (token_of_a_later_kicad 1))')
    assert lib_refresh._differences(old, new) == (["token_of_a_later_kicad"], ["in_bom"])
    unit = parse_string('(symbol "S0" (symbol "S0_2_1"))'), parse_string('(symbol "S0")')
    assert lib_refresh._differences(*unit) == (["unit 2 style 1"], [])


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


# --------------------------------------------------------------------------- library fields that are drawn


def test_in_a_symbol_that_draws_a_variable_every_node_counts():
    def symbol(flag: str, text: str) -> SExp:
        return parse_string(f'(symbol "S0" (in_bom {flag}) (symbol "S0_0_1" (text "{text}" (at 0 0 0))))')

    assert lib_refresh._differences(symbol("yes", "${X}"), symbol("no", "${X}")) == (["in_bom"], [])
    assert lib_refresh._differences(symbol("yes", "X"), symbol("no", "X")) == ([], ["in_bom"])


def test_a_long_list_says_that_it_is_cut():
    many = [str(i) for i in range(lib_refresh.MAX_LISTED + 3)]
    assert lib_refresh._listed(many)[-1] == "... and 3 more" and lib_refresh._listed(many[:3]) == many[:3]


# --------------------------------------------------------------------------- the rest of the drawing


# --------------------------------------------------------------------------- point 2: lib_name copies


BIG = BODY.replace("2.54", "2.6")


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
