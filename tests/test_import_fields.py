"""GitHub issue 346: the schematic import copies the symbol's fields (the kicad-cli netlist's
``(fields ...)``), DNP and exclude_from_bom to the footprints, as KiCad 10.0's
``BOARD_NETLIST_UPDATER::updateFootprintParameters`` does. New footprints always get them;
existing ones only with ``update_fields``; extra properties go only with ``remove_extra_fields``.
A new field is hidden, on the Fab layer of the footprint's side, at the footprint's position.

Fixtures are built through the write layer on tmp copies, never by text edits.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_file

from boardproof import kicad_cli
from boardproof import schematic_import as si
from boardproof import write_layer
from boardproof.kicad_cli import find_kicad_cli
from tests._fixture_copy import copy_fixture
from tests.test_schematic_import import _first_revision

REPO = Path(__file__).resolve().parents[1]
RUNG1 = REPO / "evals" / "rung1"
NAME = "rung1_usbc_attiny1616"


def _cli() -> bool:
    try:
        find_kicad_cli()
        return True
    except Exception:  # noqa: BLE001
        return False


needs_cli = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")


def _import(pcb: Path, out: Path, **flags) -> dict:
    proposal = si.propose_schematic_import(pcb, output_dir=out, **flags)
    assert proposal["status"] == "proposed", proposal
    return si.confirm_schematic_import(pcb, proposal["revision_token"])


@pytest.fixture()
def imported(tmp_path: Path) -> Path:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    return _first_revision(tmp_path / "proj" / f"{NAME}.kicad_pcb", tmp_path, "first") / f"{NAME}.kicad_pcb"


def _netlist_fields(sch: Path, tmp: Path) -> dict[str, dict[str, str]]:
    out = kicad_cli.export_netlist(sch, tmp / "truth.kicad_net")
    return {c["reference"]: c["fields"] for c in si._netlist_components(parse_file(str(out)))}


def _fp(root: SExp, ref: str) -> SExp:
    return next(fp for fp in root.children if fp.name == "footprint" and si._reference_of(fp) == ref)


def _prop(fp: SExp, name: str) -> SExp | None:
    return next((p for p in fp.children if p.name == "property" and str(p.values[0]) == name), None)


def _edit(pcb: Path, change) -> None:
    root = write_layer.load(pcb)
    change(root)
    write_layer.save(root, pcb)


@needs_cli
def test_new_footprints_get_every_field_as_kicad_adds_it(tmp_path: Path) -> None:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    assert _import(tmp_path / "proj" / f"{NAME}.kicad_pcb", tmp_path / "first")["status"] == "imported"  # a real first import
    imported = tmp_path / "first" / f"{NAME}.kicad_pcb"
    truth = _netlist_fields(tmp_path / "proj" / f"{NAME}.kicad_sch", tmp_path)
    root = parse_file(str(imported))
    checked = 0
    for ref, fields in truth.items():
        fp = _fp(root, ref)
        for name, value in fields.items():
            if name in ("Footprint",) or (name in ("Datasheet", "Description") and not value):
                continue
            prop = _prop(fp, name)
            assert prop is not None and str(prop.values[1]) == value, (ref, name)
            checked += 1
    assert checked >= 20
    c1 = write_layer.serialise(_prop(_fp(root, "C1"), "MPN"), compact=True)
    assert c1 == (
        '(property "MPN" "CL21A106KAYNNNE" (at 0 0 0) (unlocked yes) (layer "F.Fab") (hide yes) '
        "(effects (font (size 1 1) (thickness 0.15))))"
    )
    assert "mirror" not in c1


@needs_cli
def test_without_update_fields_an_existing_footprint_keeps_its_properties(imported: Path, tmp_path: Path) -> None:
    _edit(imported, lambda r: write_layer.set_string(_prop(_fp(r, "C1"), "MPN"), 1, "OLD"))
    assert _import(imported, tmp_path / "out")["status"] == "imported"
    assert str(_prop(_fp(parse_file(str(tmp_path / "out" / imported.name)), "C1"), "MPN").values[1]) == "OLD"


def _stale_c1(root: SExp) -> None:
    fp = _fp(root, "C1")
    mpn = _prop(fp, "MPN")
    write_layer.set_string(mpn, 1, "OLD")
    write_layer.set_number(mpn.find("at"), 0, 1.5)
    write_layer.set_string(mpn.find("layer"), 0, "F.SilkS")
    mpn.children[:] = [c for c in mpn.children if c.name != "hide"]
    fp.children.append(SExp.list("property", write_layer.string("Extra"), write_layer.string("x")))
    fp.find("attr").children.append(write_layer.symbol("dnp"))


@needs_cli
def test_update_fields_sets_values_and_flags_and_keeps_position_layer_and_hide(imported: Path, tmp_path: Path) -> None:
    _edit(imported, _stale_c1)
    before = write_layer.serialise(_prop(_fp(write_layer.load(imported), "C1"), "MPN"), compact=True)
    result = _import(imported, tmp_path / "out", update_fields=True)
    assert result["status"] == "imported", result
    fp = _fp(parse_file(str(tmp_path / "out" / imported.name)), "C1")
    after = write_layer.serialise(_prop(fp, "MPN"), compact=True)
    assert after == before.replace('"OLD"', '"CL21A106KAYNNNE"')
    assert _prop(fp, "Extra") is not None and _prop(fp, "KiLib_Generator") is not None
    assert "dnp" not in si._attr_flags(fp)


@needs_cli
def test_remove_extra_fields_removes_only_non_mandatory_extras(imported: Path, tmp_path: Path) -> None:
    _edit(imported, _stale_c1)
    assert _import(imported, tmp_path / "out", update_fields=True, remove_extra_fields=True)["status"] == "imported"
    fp = _fp(parse_file(str(tmp_path / "out" / imported.name)), "C1")
    names = [str(p.values[0]) for p in fp.children if p.name == "property"]
    assert names == ["Reference", "Value", "LCSC", "MPN"]


def test_remove_extra_fields_needs_update_fields(tmp_path: Path) -> None:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "o", remove_extra_fields=True)
    assert result["status"] == "error" and "update_fields" in result["reason"]


@needs_cli
def test_a_second_update_changes_nothing(imported: Path, tmp_path: Path) -> None:
    assert _import(imported, tmp_path / "a", update_fields=True)["status"] == "imported"
    assert (tmp_path / "a" / imported.name).read_bytes() == imported.read_bytes()


@needs_cli
@pytest.mark.parametrize("name", ["value", "REFERENCE", "datasheet", "Value"])
def test_a_field_named_like_a_mandatory_one_is_refused(monkeypatch, tmp_path: Path, name: str) -> None:
    real = si._netlist_components

    def with_field(tree):
        comps = real(tree)
        comps[0]["fields"][name] = "x"
        return comps

    monkeypatch.setattr(si, "_netlist_components", with_field)
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    before = pcb.read_bytes()
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "o")
    assert result["status"] == "blocked" and name in result["reason"], result
    assert result["revision_token"] is None and pcb.read_bytes() == before


@needs_cli
def test_dnp_and_exclude_from_bom_follow_the_schematic(monkeypatch, imported: Path, tmp_path: Path) -> None:
    real = si._netlist_components

    def flagged(tree):
        comps = real(tree)
        for c in comps:
            if c["reference"] == "C1":
                c["dnp"] = c["exclude_from_bom"] = True
        return comps

    monkeypatch.setattr(si, "_netlist_components", flagged)
    assert _import(imported, tmp_path / "out", update_fields=True)["status"] == "imported"
    fp = _fp(parse_file(str(tmp_path / "out" / imported.name)), "C1")
    assert si._attr_flags(fp) == ["smd", "exclude_from_bom", "dnp"]


# --- the self-check fires on a corrupted write (each guard against its mutant) ---------------

@needs_cli
@pytest.mark.parametrize(
    "corrupt, words",
    [
        (lambda fp: write_layer.set_string(_prop(fp, "MPN"), 1, "WRONG"), "MPN"),
        (lambda fp: write_layer.set_number(_prop(fp, "MPN").find("at"), 0, 9), "besides its value"),
        (lambda fp: fp.children.remove(_prop(fp, "Extra")), "was removed"),
        (lambda fp: fp.find("attr").children.append(write_layer.symbol("dnp")), "dnp"),
    ],
)
def test_a_corrupted_sync_is_not_verified(monkeypatch, imported: Path, tmp_path: Path, corrupt, words: str) -> None:
    _edit(imported, lambda r: _fp(r, "C1").children.append(
        SExp.list("property", write_layer.string("Extra"), write_layer.string("x"))))
    real = si._sync_fields

    def bad(root, plan, targets, remove_extra):
        real(root, plan, targets, remove_extra)
        corrupt(_fp(root, "C1"))

    monkeypatch.setattr(si, "_sync_fields", bad)
    result = _import(imported, tmp_path / "out", update_fields=True)
    assert result.get("code") == "write_not_verified", result
    assert words in str(result)
    assert not (tmp_path / "out" / imported.name).exists()


@needs_cli
def test_a_property_change_on_a_footprint_not_synced_is_not_verified(monkeypatch, imported: Path, tmp_path: Path) -> None:
    real = si._sync_fields

    def bad(root, plan, targets, remove_extra):
        real(root, plan, targets, remove_extra)
        write_layer.set_string(_prop(_fp(root, "C1"), "MPN"), 1, "WRONG")

    monkeypatch.setattr(si, "_sync_fields", bad)
    result = _import(imported, tmp_path / "out")
    assert result.get("code") == "write_not_verified" and "not synced" in str(result), result


@needs_cli
def test_extras_left_behind_with_remove_extra_fields_are_not_verified(monkeypatch, imported: Path, tmp_path: Path) -> None:
    monkeypatch.setattr(si, "_sync_fields", lambda root, plan, targets, remove_extra: None)
    result = _import(imported, tmp_path / "out", update_fields=True, remove_extra_fields=True)
    assert result.get("code") == "write_not_verified" and "KiLib_Generator" in str(result), result


def test_a_new_field_on_a_back_side_rotated_footprint_goes_hidden_to_b_fab() -> None:
    fp = SExp.list("footprint", write_layer.string("X:Y"), SExp.list("layer", write_layer.string("B.Cu")),
                   SExp.list("at", write_layer.number(1), write_layer.number(2), write_layer.number(90)))
    plan = {"symbol_fields": {"": {"fields": {"MPN": "m"}, "dnp": False, "exclude_from_bom": False}}}
    root = SExp.list("kicad_pcb", fp)
    si._sync_fields(root, plan, {""}, False)
    assert write_layer.serialise(_prop(fp, "MPN"), compact=True) == (
        '(property "MPN" "m" (at 0 0 90) (unlocked yes) (layer "B.Fab") (hide yes) (effects (font (size 1 1) (thickness 0.15)) (justify mirror)))'
    )


def test_the_propose_tool_text_names_the_field_sync() -> None:
    server = (REPO / "src" / "boardproof" / "server.py").read_text(encoding="utf-8")
    assert server.count("schematic_import.FIELDS_SENTENCE") == 1
    assert "update_fields" in si.FIELDS_SENTENCE and "remove_extra_fields" in si.FIELDS_SENTENCE
    assert "also overwrites their Value from the netlist" in si.FIELDS_SENTENCE  # issue 404


def _plan_for(fields: dict, layer: str = "F.Cu") -> tuple[SExp, SExp, dict]:
    fp = SExp.list("footprint", write_layer.string("X:Y"), SExp.list("layer", write_layer.string(layer)),
                   SExp.list("at", write_layer.number(1), write_layer.number(2)))
    plan = {"symbol_fields": {"": {"fields": fields, "dnp": False, "exclude_from_bom": False}}}
    return SExp.list("kicad_pcb", fp), fp, plan


def test_component_class_is_not_copied_as_kicad_strips_it() -> None:
    root, fp, plan = _plan_for({"Component Class": "power", "MPN": "m"})
    si._sync_fields(root, plan, {""}, True)
    assert _prop(fp, "Component Class") is None and _prop(fp, "MPN") is not None


def test_the_board_setup_fab_text_defaults_style_a_new_field() -> None:
    root, fp, plan = _plan_for({"MPN": "m"})
    plan["fab_text"] = {"fab_text_size_h": 0.6, "fab_text_size_v": 0.7, "fab_text_thickness": 0.1,
                        "fab_text_italic": True, "fab_text_upright": True}
    si._sync_fields(root, plan, {""}, False)
    assert write_layer.serialise(_prop(fp, "MPN").find("effects"), compact=True) == (
        "(effects (font (size 0.6 0.7) (thickness 0.1) (italic yes)))"
    )


def test_fab_text_defaults_are_read_from_the_project_and_bad_ones_block(tmp_path: Path) -> None:
    pcb = tmp_path / "b.kicad_pcb"
    assert si._fab_text_defaults(pcb) == si._FAB_STOCK  # no project file: KiCad's stock values
    pro = pcb.with_suffix(".kicad_pro")
    write_layer.save_project({"board": {"design_settings": {"defaults": {"fab_text_size_h": 0.6}}}}, pro)
    assert si._fab_text_defaults(pcb)["fab_text_size_h"] == 0.6
    write_layer.save_project({"board": {"design_settings": {"defaults": {"fab_text_size_h": "big"}}}}, pro)
    with pytest.raises(si._Blocked):
        si._fab_text_defaults(pcb)
    write_layer.save_project({"board": {"design_settings": {"defaults": {"fab_text_upright": "yes"}}}}, pro)
    with pytest.raises(si._Blocked):
        si._fab_text_defaults(pcb)


def _two_variant_parts(monkeypatch, pcb: Path, tmp_path: Path) -> tuple[str, str]:
    """Marks the netlist's first two parts as having variants; returns (base-footprint ref, held ref).
    The held ref's board footprint is renamed to another library id, as a variant's footprint would be."""
    real = si._netlist_components
    marked: list[str] = []

    def with_variants(tree):
        comps = real(tree)
        for c in comps[:2]:
            c["variants"] = True
        marked[:] = [c["reference"] for c in comps[:2]]
        return comps

    monkeypatch.setattr(si, "_netlist_components", with_variants)
    si.propose_schematic_import(pcb, output_dir=tmp_path / "probe")
    base, held = marked
    node = '(variant (name "JLCPCB") (dnp yes) (field (name "MPN") (value "X")))'

    def mark(root):
        from kicad_tools.sexp import parse_string
        for ref in (base, held):
            fp = _fp(root, ref)
            fp.append(parse_string(node))
            write_layer.set_string(_prop(fp, "Value"), 1, "stale")
        write_layer.set_string(_fp(root, held), 0, "Variant:Other_Footprint")

    _edit(pcb, mark)
    return base, held


def _variant_nodes(pcb: Path, ref: str) -> list[str]:
    return [c.to_string() for c in _fp(parse_file(str(pcb)), ref).children if c.name == "variant"]


@needs_cli
def test_a_part_with_design_variants_gets_base_fields_and_keeps_its_variant_nodes(
        imported: Path, monkeypatch, tmp_path: Path) -> None:
    """Issue 428: variants no longer block; a variant part on its base footprint gets the base fields,
    one on another footprint (maybe a variant's, KiCad's firstAssociatedVariant) is not written; both
    keep their (variant ...) nodes byte for byte, and the result names them."""
    base, held = _two_variant_parts(monkeypatch, imported, tmp_path)
    before = {r: _variant_nodes(imported, r) for r in (base, held)}
    assert all(before.values())
    proposal = si.propose_schematic_import(imported, output_dir=tmp_path / "second", update_fields=True, detail=True)
    assert proposal["status"] == "proposed", proposal
    assert proposal["variant_refs"] == sorted([base, held], key=si._natural_key)
    assert proposal["variant_held"] == [held] and "confirm_assembly_variants" in proposal["variant_note"]
    assert held not in [m["reference"] for m in proposal.get("footprint_mismatches", [])]
    assert si.confirm_schematic_import(imported, proposal["revision_token"])["status"] == "imported"
    out = tmp_path / "second" / imported.name
    root = parse_file(str(out))
    assert str(_prop(_fp(root, base), "Value").values[1]) != "stale"
    assert str(_prop(_fp(root, held), "Value").values[1]) == "stale"
    assert {r: _variant_nodes(out, r) for r in (base, held)} == before


@needs_cli
def test_replace_footprints_never_swaps_a_variant_part_on_another_footprint(
        imported: Path, monkeypatch, tmp_path: Path) -> None:
    _, held = _two_variant_parts(monkeypatch, imported, tmp_path)
    proposal = si.propose_schematic_import(imported, output_dir=tmp_path / "second", replace_footprints=True, detail=True)
    assert proposal["status"] == "proposed", proposal
    assert held not in [w["reference"] for w in proposal.get("footprints_replaced", [])]
    assert si.confirm_schematic_import(imported, proposal["revision_token"])["status"] == "imported"
    assert str(_fp(parse_file(str(tmp_path / "second" / imported.name)), held).values[0]) == "Variant:Other_Footprint"


@needs_cli
@pytest.mark.parametrize("board_only", [True, False])
def test_a_board_only_footprint_is_not_an_orphan(imported: Path, tmp_path: Path, board_only: bool) -> None:
    """Issue 428 side finding: a 'Not in schematic' footprint (attr board_only) has no symbol by design;
    KiCad never deletes one (FP_BOARD_ONLY), so it is not listed as an orphan. Control: without the flag it is."""
    from kicad_tools.sexp import parse_string


    def add(root):
        fp = next(c for c in root.children if c.name == "footprint")
        write_layer.set_string(_prop(fp, "Reference"), 1, "HS1")
        if board_only:
            old = next((c for c in fp.children if c.name == "attr"), None)
            if old is not None:
                write_layer.set_symbol(old, len(old.children), "board_only")
            else:
                fp.append(parse_string("(attr board_only)"))

    _edit(imported, add)
    got = si.propose_schematic_import(imported, output_dir=tmp_path / "o", detail=True)
    assert got["status"] == "proposed", got
    assert ("HS1" in got["orphans"]) is not board_only, got["orphans"]


def test_the_variant_reader_sees_a_variants_block() -> None:
    from kicad_tools.sexp import parse_string
    tree = parse_string('(export (components (comp (ref "R1") (value "1k") (variants (variant (name "A"))))))')
    assert si._netlist_components(tree)[0]["variants"] is True


def test_an_unmirrored_new_back_side_field_fails_the_self_check() -> None:
    root, fp, plan = _plan_for({"MPN": "m"}, layer="B.Cu")
    si._sync_fields(root, plan, {""}, False)
    sync = {"targets": {""}, "before_props": {}, "remove_extra": False}
    assert si._fields_problem(root, plan, sync) is None
    effects = _prop(fp, "MPN").find("effects")
    effects.children[:] = [c for c in effects.children if c.name != "justify"]
    assert "not mirrored" in si._fields_problem(root, plan, sync)[0]


@pytest.mark.parametrize("upright, token", [(False, True), (True, False)])
def test_fab_text_upright_decides_the_unlocked_token(upright: bool, token: bool) -> None:
    """KiCad 10 pcb_io_kicad_sexpr.cpp: ``if( parentFP && !aText->IsKeepUpright() )`` writes
    ``(unlocked yes)``; StyleFromSettings takes keep-upright from fab_text_upright."""
    root, fp, plan = _plan_for({"MPN": "m"})
    plan["fab_text"] = {**si._FAB_STOCK, "fab_text_upright": upright}
    si._sync_fields(root, plan, {""}, False)
    assert ("(unlocked yes)" in write_layer.serialise(_prop(fp, "MPN"), compact=True)) is token


def test_a_custom_field_named_dnp_is_not_the_dnp_flag() -> None:
    """Issue 428 delta: the DNP flag is (property (name "dnp")) with no value; a custom field named dnp
    carries a (value ..) and is no flag (the rule of sheet_editing, issue 273)."""
    from kicad_tools.sexp import parse_string
    tree = parse_string('(export (components (comp (ref "R1") (value "1k") (property (name "dnp") (value "no")))'
                        ' (comp (ref "R2") (value "1k") (property (name "dnp")))))')
    got = {c["reference"]: c["dnp"] for c in si._netlist_components(tree)}
    assert got == {"R1": False, "R2": True}


@needs_cli
def test_update_fields_writes_the_netlist_value_issue_404(imported: Path, tmp_path: Path) -> None:
    truth = str(_prop(_fp(write_layer.load(imported), "C1"), "Value").values[1])
    _edit(imported, lambda r: write_layer.set_string(_prop(_fp(r, "C1"), "Value"), 1, "OLDVALUE"))
    assert _import(imported, tmp_path / "out", update_fields=True)["status"] == "imported"
    fp = _fp(parse_file(str(tmp_path / "out" / imported.name)), "C1")
    assert str(_prop(fp, "Value").values[1]) == truth != "OLDVALUE"


@needs_cli
def test_without_update_fields_a_stale_value_stays(imported: Path, tmp_path: Path) -> None:
    _edit(imported, lambda r: write_layer.set_string(_prop(_fp(r, "C1"), "Value"), 1, "OLDVALUE"))
    assert _import(imported, tmp_path / "out")["status"] == "imported"
    assert str(_prop(_fp(parse_file(str(tmp_path / "out" / imported.name)), "C1"), "Value").values[1]) == "OLDVALUE"


@needs_cli
def test_a_sync_that_leaves_the_value_stale_is_not_verified_issue_404(monkeypatch, imported: Path, tmp_path: Path) -> None:
    real = si._sync_fields

    def bad(root, plan, targets, remove_extra):
        real(root, plan, targets, remove_extra)
        write_layer.set_string(_prop(_fp(root, "C1"), "Value"), 1, "OLDVALUE")

    monkeypatch.setattr(si, "_sync_fields", bad)
    result = _import(imported, tmp_path / "out", update_fields=True)
    assert result.get("code") == "write_not_verified" and "Value" in str(result), result
