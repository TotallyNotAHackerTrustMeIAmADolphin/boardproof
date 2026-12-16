"""Issue 183: the schematic import's field sync reads a private field, written
``(property private "Name" "Value" ...)``, by its real name and writes its value in place.
Fixtures are built through the write layer (``write_layer.symbol("private")``)."""

from __future__ import annotations

from kicad_tools.sexp import SExp

from boardproof import schematic_import as si
from boardproof import sheet_tree, write_layer


def _prop(name: str, value: str, private: bool = False) -> SExp:
    flag = [write_layer.symbol("private")] if private else []
    return SExp.list("property", *flag, write_layer.string(name), write_layer.string(value),
                     SExp.list("at", write_layer.number(0), write_layer.number(0)),
                     SExp.list("layer", write_layer.string("F.Fab")))


def _board(*props: SExp) -> tuple[SExp, SExp]:
    fp = SExp.list("footprint", write_layer.string("X:Y"), SExp.list("layer", write_layer.string("F.Cu")),
                   _prop("Reference", "R1", private=True), *props)
    return SExp.list("kicad_pcb", fp), fp


def _plan(fields: dict) -> dict:
    return {"symbol_fields": {"R1": {"fields": fields, "dnp": False, "exclude_from_bom": False}}}


def _parts(fp: SExp) -> list[tuple[str, str, bool]]:
    return [sheet_tree.property_parts(c) for c in fp.children if c.name == "property"]


def test_a_private_reference_is_read_by_its_name() -> None:
    _root, fp = _board()
    assert si._reference_of(fp) == "R1"


def test_sync_updates_a_private_field_in_place_and_keeps_name_and_flag() -> None:
    root, fp = _board(_prop("MPN", "old", private=True))
    si._sync_fields(root, _plan({"MPN": "new"}), {"R1"}, False)
    assert _parts(fp) == [("Reference", "R1", True), ("MPN", "new", True)]


def test_remove_extra_keeps_a_wanted_private_field_and_drops_an_unwanted_one() -> None:
    root, fp = _board(_prop("MPN", "m", private=True), _prop("Note", "x", private=True))
    si._sync_fields(root, _plan({"MPN": "m"}), {"R1"}, True)
    assert _parts(fp) == [("Reference", "R1", True), ("MPN", "m", True)]


def test_snapshot_keys_a_private_field_by_its_name_and_rest_excludes_the_value() -> None:
    root, _fp = _board(_prop("MPN", "m", private=True))
    snap = si._property_snapshot(root)
    assert [(n, v) for n, v, _r in snap["R1"]] == [("Reference", "R1"), ("MPN", "m")]
    assert snap["R1"][1][2] == 'private (at 0 0) (layer "F.Fab")'


def test_the_mirror_check_reports_a_private_back_side_field_by_its_name() -> None:
    root, fp = _board()
    before = si._property_snapshot(root)
    back = _prop("MPN", "m", private=True)
    write_layer.set_string(back.find("layer"), 0, "B.Fab")
    fp.children.append(back)
    problem = si._fields_problem(root, _plan({"MPN": "m"}), {"targets": {"R1"}, "before_props": before, "remove_extra": False})
    assert problem is not None and "'MPN' is not mirrored" in problem[0], problem


def test_a_toggled_private_flag_is_reported_as_a_change_besides_the_value() -> None:
    root, fp = _board(_prop("MPN", "m", private=True))
    before = si._property_snapshot(root)
    mpn = fp.children[-1]
    mpn.children.remove(mpn.children[0])  # the sync dropped the flag
    problem = si._fields_problem(root, _plan({"MPN": "m"}), {"targets": {"R1"}, "before_props": before, "remove_extra": False})
    assert problem is not None and "'MPN' changed besides its value" in problem[0], problem


def test_the_swap_writes_a_private_footprint_field_in_place() -> None:
    fp = SExp.list("footprint", write_layer.string("Old:X"), SExp.list("layer", write_layer.string("F.Cu")),
                   SExp.list("at", write_layer.number(1), write_layer.number(2)), _prop("Footprint", "Old:X", private=True))
    si._swap_footprint(fp, {"schematic": "New:Y"}, SExp.list("footprint", write_layer.string("New:Y")))
    assert _parts(fp) == [("Footprint", "New:Y", True)]
