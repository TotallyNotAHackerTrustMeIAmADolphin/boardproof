"""KiCad writes a private field as ``(property private "Name" "Value" ...)`` (issue 183).

Every raw property reader outside sheet_editing must read the name and value past the
``private`` flag; a field literally named "private" stays a plain field."""

from __future__ import annotations

from kicad_tools.sexp import parse_string

from boardproof import assembly_variants, courtyard_rewrite, field_check, part_adoption, property_rename, sheet_tree

_PRIV = '(property private "Note" "secret" (at 0 0 0))'


def _node(text: str):
    return parse_string(text)


def test_property_parts_reads_past_the_private_flag():
    assert sheet_tree.property_parts(_node(_PRIV)) == ("Note", "secret", True)
    assert sheet_tree.property_parts(_node('(property "Reference" "R1" (at 0 0 0))')) == ("Reference", "R1", False)
    assert sheet_tree.property_parts(_node('(property "private" "x" (at 0 0 0))')) == ("private", "x", False)


def test_assembly_variants_finds_footprint_whose_private_field_comes_first():
    board = _node(f'(kicad_pcb (footprint "R" {_PRIV} (property "Reference" "R7")))')
    assert list(assembly_variants._footprints(board)) == ["R7"]


def test_courtyard_reference_with_private_field_first():
    assert courtyard_rewrite._reference(_node(f'(footprint "R" {_PRIV} (property "Reference" "R7"))')) == "R7"


def test_field_check_and_part_adoption_key_private_field_by_its_name():
    sym = _node(f'(symbol {_PRIV} (property "Value" "10k"))')
    assert field_check._props(sym) == {"Note": "secret", "Value": "10k"}
    assert part_adoption._properties(sym) == {"Note": "secret", "Value": "10k"}


def test_rename_property_renames_a_private_field_and_keeps_the_flag():
    root = _node(f'(kicad_sch (symbol (lib_id "x:y") (uuid "u1") (property "Reference" "R1") {_PRIV}))')
    done, conflicts = property_rename._rename(root, "Note", "Remark")
    assert not conflicts and [r["value"] for r in done] == ["secret"]
    prop = [p for p in root.find_all("property") if sheet_tree.property_parts(p)[2]][0]
    assert sheet_tree.property_parts(prop) == ("Remark", "secret", True)


def test_a_quoted_private_name_is_a_plain_field_not_the_flag():
    assert sheet_tree.property_parts(_node('(property "private" "Note" "v")')) == ("private", "Note", False)


def test_part_adoption_keeps_an_empty_named_property():
    assert part_adoption._properties(_node('(symbol (property "" "x"))')) == {"": "x"}
