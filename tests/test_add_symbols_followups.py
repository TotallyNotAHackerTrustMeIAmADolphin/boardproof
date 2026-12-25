"""Follow-ups of former issue 170 (issue 183): the cause of an edge-white-space refusal, library fields at the rotated and
mirrored library offset, an empty library field never wiping a filled one, a duplicate reference across calls, and
annotated and unannotated mirrors mixed in one call."""

from __future__ import annotations

import pytest
from kicad_tools.sexp import parse_string

from boardproof import sheet_editing, write_layer
from boardproof.toolsets import library as library_toolset
from tests.test_add_symbols_library_fields import (
    _LIB,
    _bytes,
    _node,
    _placed_r,
    _props,
    _spec,
    _symbol,
    _tools,
)
from boardproof.toolsets import project as project_toolset
from pathlib import Path


@pytest.fixture(name="sheet")
def _sheet(tmp_path) -> Path:
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    lib = tmp_path / "proj" / "lib" / "parts.kicad_sym"
    lib.parent.mkdir(parents=True, exist_ok=True)
    write_layer.save(parse_string(_LIB), lib)
    registered = _tools(library_toolset)["register_library_asset"](str(tmp_path / "proj"), symbol_lib_path=str(lib))
    assert registered["symbol"]["status"] == "ok", registered
    return Path(made["schematic_path"])



def _field_at(sch, ref: str, name: str) -> list[float]:
    prop = sheet_editing._property(_node(sch, ref), name)
    return [round(c.value, 4) for c in prop.find_children("at")[0].children]


@pytest.fixture
def offset_sheet(sheet, tmp_path):
    """The sheet with a second project library whose LCSC field sits at (2.54, 1.27) in the library."""
    sym = _symbol("Off", [])
    sym = sym.replace('(property "Value" "Off" (at 0 0 0)', '(property "Value" "Off" (at 0 0 0)', 1)
    sym = sym.replace("(in_bom yes)", '(in_bom yes) (property "LCSC" "C1" (at 2.54 1.27 0) (effects (font (size 1.27 1.27)))) ', 1)
    lib = tmp_path / "proj" / "lib" / "offs.kicad_sym"
    write_layer.save(parse_string('(kicad_symbol_lib (version 20231120) (generator "test") (generator_version "8.0") ' + sym + ")"), lib)
    reg = _tools(library_toolset)["register_library_asset"](str(tmp_path / "proj"), symbol_lib_path=str(lib))
    assert reg["symbol"]["status"] == "ok", reg
    return sheet


@pytest.mark.parametrize("extra, expected", [
    ({}, [53.34, 49.53]),                                # library (2.54, 1.27), Y up -> sheet (+2.54, -1.27)
    ({"rotation": 90, "mirror": "y"}, [52.07, 48.26]),   # rotate (-1.27, 2.54), mirror y (1.27, 2.54), Y down (1.27, -2.54)
    ({"rotation": 180}, [48.26, 52.07]),
    ({"mirror": "x"}, [53.34, 52.07]),
])
def test_a_new_library_field_sits_at_the_rotated_and_mirrored_library_offset(offset_sheet, extra, expected):
    assert _tools()["add_symbols"](str(offset_sheet), [_spec("D1", lib="offs:Off", **extra)])["status"] == "ok"
    assert _field_at(offset_sheet, "D1", "LCSC")[:2] == expected


def test_an_edge_white_space_field_text_names_its_cause(sheet):
    before = _bytes(sheet)
    result = _tools()["add_symbols"](str(sheet), [_spec(properties={"Footprint": " Mine:X "})])
    assert result["error"] == "write_not_verified" and "white space at the ends" in result["reason"], result
    assert _bytes(sheet) == before


def test_replace_symbols_library_fields_does_not_wipe_an_assigned_footprint_with_an_empty_library_one(sheet):
    _placed_r(sheet)
    result = _tools()["replace_symbols"](str(sheet), [{"reference": "D1", "lib_id": "parts:Bare", "library_fields": True}])
    assert result.get("ok") is True, result
    assert _props(sheet, "D1")["Footprint"][0] == "Mine:Assigned"
    assert "Footprint" not in result["replaced"][0]["library_fields_taken"]


def test_a_second_call_with_an_annotated_reference_and_unit_already_on_the_sheet_is_refused(sheet):
    assert _tools()["add_symbols"](str(sheet), [_spec("D1")])["status"] == "ok"
    before = _bytes(sheet)
    result = _tools()["add_symbols"](str(sheet), [_spec("D1", x=76.2)])
    assert result["code"] == "duplicate_reference" and "D1" in result["reason"], result
    assert _bytes(sheet) == before
    assert _tools()["add_symbols"](str(sheet), [_spec("D1", x=76.2, unit=2)])["status"] == "ok"  # another unit is no duplicate
    assert _tools()["add_symbols"](str(sheet), [_spec("D?", x=101.6), _spec("D?", x=127)])["status"] == "ok"  # unannotated


def test_annotated_and_unannotated_mirrors_mix_in_one_call(sheet):
    result = _tools()["add_symbols"](str(sheet), [
        _spec("D1", mirror="y"), _spec("D?", x=76.2), _spec("D2", x=101.6, mirror="x"), _spec("D?", x=127, mirror="y")])
    assert result["status"] == "ok", result
    nodes = [n for n in write_layer.load(sheet).children if not n.is_atom and n.name == "symbol" and n.find_children("lib_id")]
    assert [sheet_editing._mirror(n) for n in nodes] == ["y", "", "x", "y"]


def test_keep_filled_treats_a_library_tilde_as_empty():
    node = parse_string('(symbol (lib_id "p:D") (at 50.8 50.8 0) (property "Datasheet" "http://mine" (at 0 0 0))'
                        ' (property "Footprint" "Mine:A" (at 0 0 0)))')
    entry = parse_string('(symbol "D" (property "Datasheet" "~" (at 0 0 0)) (property "Footprint" "" (at 0 0 0)))')
    assert sheet_editing.take_library_fields(node, entry, keep_filled=True) == {}
    assert sheet_editing._property(node, "Datasheet").get_string(1) == "http://mine"


def test_two_identical_annotated_specs_in_one_call_are_refused(sheet):
    before = _bytes(sheet)
    result = _tools()["add_symbols"](str(sheet), [_spec("D1"), _spec("D1", x=76.2)])
    assert result["code"] == "duplicate_reference" and "D1" in result["reason"], result
    assert _bytes(sheet) == before
