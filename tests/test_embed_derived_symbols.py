"""add_symbols, add_labels and replace_symbols embed a library symbol that extends another as KiCad does, or refuse it
(GitHub issue 607), with real kicad-cli. The judge is KiCad: no ``lib_symbol_mismatch`` in ERC, the pins in the netlist.

Project and helpers are those of ``tests/test_refresh_lib_symbols.py`` and ``tests/test_refresh_lib_symbols_drawing.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import sheet_editing, symbol_libs, write_layer
from tests._table import pick
from tests import test_refresh_lib_symbols as base
from tests.test_refresh_lib_symbols import (
    DUAL,
    OTHER,
    P1,
    P2,
    _bytes,
    _embedded,
    _kids,
    _mismatches,
    _part,
    _symbol_node,
    _text,
    _tools,
)
from tests.test_refresh_lib_symbols_drawing import (
    FIELDS,
    INHERITED,
    _derived,
    _family,
    _field,
    _set_versioned_library,
)

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

# the fixtures of the base module, used here by name
template, sheet = base.template, base.sheet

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

# --------------------------------------------------------------------------- the plain copy is missing: lib_name only


ODD_EXTENDS = {"no_value": "(extends)", "two": '(extends "") (extends "7805")', "unquoted": "(extends 7805)", "two_values": '(extends "7805" "Base")'}


@pytest.mark.parametrize("odd", pick(ODD_EXTENDS, 1, 2))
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
