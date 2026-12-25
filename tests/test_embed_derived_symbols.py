"""add_symbols, add_labels and replace_symbols embed a library symbol that extends another as KiCad does, or refuse it
(GitHub issue 607), with real kicad-cli. The judge is KiCad: no ``lib_symbol_mismatch`` in ERC, the pins in the netlist.

Project and helpers are those of ``tests/test_refresh_lib_symbols.py`` and ``tests/test_refresh_lib_symbols_drawing.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, lib_refresh, sheet_editing, symbol_libs, write_layer
from tests import test_refresh_lib_symbols as base
from tests import test_refresh_lib_symbols_drawing as drawing
from tests.test_refresh_lib_symbols import DUAL, OTHER, P1, P2, _bytes, _embedded, _kids, _mismatches, _part, _pin, _symbol_node, _text, _tools
from tests.test_refresh_lib_symbols_drawing import FIELDS, FONT, INHERITED, _derived, _family, _field, _set_versioned_library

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


@pytest.mark.parametrize("version", [NEW])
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


# --------------------------------------------------------------------------- the plain copy is missing: lib_name only


def test_a_project_power_symbol_can_be_placed_a_second_time(sheet):
    pin = _pin("1", "RAIL", 0, 0, 90).replace("pin passive", "pin power_in")
    _library(sheet, f'(symbol "RAIL" (power) (in_bom yes) (on_board yes) (property "Reference" "#PWR" (at 0 0 0) {FONT}) (property "Value" "RAIL" (at 0 0 0) {FONT}) (symbol "RAIL_1_1" {pin}))')
    for y in (46.99, 54.61):
        out = _tools()["add_labels"](str(sheet), [{"kind": "power", "text": "parts:RAIL", "x": 101.6, "y": y}])
        assert out["status"] == "ok", out
    assert {("W1", "1"), ("W1", "2")} <= sheet_editing.nets_from(sheet)["RAIL"]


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


# --------------------------------------------------------------------------- the installed libraries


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
