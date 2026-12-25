"""Assembly variants (issue 418): propose/confirm/list against kicad-cli 10's ``--variant`` exports."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from boardproof import assembly_variants as av
from boardproof import kicad_cli
from tests import rename_fixture

pytestmark = pytest.mark.skipif(not kicad_cli.find_kicad_cli(), reason="kicad-cli needed")


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    root = rename_fixture.build(tmp_path_factory.mktemp("variants"))
    t = rename_fixture.tools()
    assert t["set_properties"](str(root), [{"reference": "R1", "set": {"LCSC": "C1000"}}])["status"] == "ok"
    return root


@pytest.fixture
def root(template, tmp_path):
    return rename_fixture.copy_of(template, tmp_path / "p")


SPEC = [
    {"name": "FabA", "description": "first fab", "symbols": [
        {"reference": "R1", "fields": {"LCSC": "C2222", "Value": "22k"}},
        {"reference": "R3", "dnp": True}]},
    {"name": "FabB", "symbols": [{"reference": "R10", "dnp": True}]},
]


def _bom(root: Path, tmp: Path, variant: str | None) -> dict[str, dict]:
    out = tmp / f"bom-{variant}.csv"
    args = ["sch", "export", "bom", "--fields", "Reference,Value,LCSC,${DNP}", "--labels", "Reference,Value,LCSC,DNP",
            "--group-by", "", "--output", str(out), str(root)]
    if variant:
        args[3:3] = ["--variant", variant]
    assert kicad_cli._run(args).returncode == 0
    with out.open(encoding="utf-8-sig", newline="") as fh:
        return {r["Reference"]: r for r in csv.DictReader(fh)}


def _confirm(root, spec):
    found = av.propose_assembly_variants(str(root), spec)
    assert found["ok"] is True, found
    return av.confirm_assembly_variants(str(root), found["revision_token"])


def test_a_variant_shows_its_overrides_and_dnp_in_kicad_cli_and_the_default_is_unchanged(root, tmp_path):
    before = _bom(root, tmp_path, None)
    done = _confirm(root, SPEC)
    assert done["ok"] is True, done
    a = _bom(root, tmp_path, "FabA")
    assert (a["R1"]["LCSC"], a["R1"]["Value"], a["R3"]["DNP"].strip() != "") == ("C2222", "22k", True)
    assert a["R10"]["DNP"].strip() == ""
    b = _bom(root, tmp_path, "FabB")
    assert b["R10"]["DNP"].strip() != "" and b["R1"]["LCSC"] == "C1000" and b["R3"]["DNP"].strip() == ""
    assert _bom(root, tmp_path, None) == before
    pro = json.loads(root.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert pro["schematic"]["variants"] == [{"name": "FabA", "description": "first fab"}, {"name": "FabB"}]


def test_the_netlist_of_a_variant_carries_the_override(root, tmp_path):
    assert _confirm(root, SPEC)["ok"] is True
    out = tmp_path / "n.net"
    assert kicad_cli._run(["sch", "export", "netlist", "--variant", "FabA", "--output", str(out), str(root)]).returncode == 0
    assert '"C2222"' in out.read_text(encoding="utf-8")


def test_list_reports_variants_per_symbol_and_an_update_merges(root):
    assert _confirm(root, SPEC)["ok"] is True
    assert _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R1", "fields": {"LCSC": "C3333"}}]}])["ok"] is True
    got = av.list_assembly_variants(str(root))
    fab_a = next(v for v in got["variants"] if v["name"] == "FabA")
    assert fab_a["description"] == "first fab"
    rows = {r["reference"]: r for r in fab_a["symbols"]}
    assert rows["R1"]["fields"] == {"LCSC": "C3333", "Value": "22k"} and rows["R3"]["dnp"] is True


@pytest.mark.parametrize(("spec", "code"), [
    ([{"name": "X", "symbols": [{"reference": "R99", "dnp": True}]}], "symbol_not_found"),
    ([{"name": "X", "symbols": [{"reference": "R1", "fields": {"NoSuch": "1"}}]}], "field_not_found"),
    ([{"name": "< default >", "symbols": [{"reference": "R1", "dnp": True}]}], "invalid_spec"),
    ([{"name": "A\nB", "symbols": [{"reference": "R1", "dnp": True}]}], "invalid_spec"),
    ([{"name": " A", "symbols": [{"reference": "R1", "dnp": True}]}], "invalid_spec"),
    ([{"name": "A", "symbols": [{"reference": "R1", "fields": {"Reference": "R7"}}]}], "invalid_spec"),
    ([{"name": "A", "symbols": [{"reference": "R1"}]}], "invalid_spec"),
])
def test_unknown_or_bad_input_is_refused_and_nothing_changes(root, spec, code):
    before = rename_fixture.snapshot(root)
    got = av.propose_assembly_variants(str(root), spec)
    assert (got["ok"], got["code"]) == (False, code), got
    assert rename_fixture.snapshot(root) == before


def test_a_name_differing_only_in_case_is_refused(root):
    assert _confirm(root, SPEC)["ok"] is True
    before = rename_fixture.snapshot(root)
    got = av.propose_assembly_variants(str(root), [{"name": "faba", "symbols": [{"reference": "R1", "dnp": True}]}])
    assert got["code"] == "variant_name_case"
    assert rename_fixture.snapshot(root) == before


def test_drift_after_the_proposal_is_refused(root):
    found = av.propose_assembly_variants(str(root), SPEC)
    t = rename_fixture.tools()
    assert t["set_properties"](str(root), [{"reference": "R2", "set": {"LCSC": "C9"}}])["status"] == "ok"
    before = rename_fixture.snapshot(root)
    got = av.confirm_assembly_variants(str(root), found["revision_token"])
    assert got["ok"] is False and got["reason"].startswith("drift_detected")
    assert rename_fixture.snapshot(root) == before


def test_a_read_back_mismatch_restores_every_file(root, monkeypatch):
    before = rename_fixture.snapshot(root)
    found = av.propose_assembly_variants(str(root), SPEC)
    monkeypatch.setattr(av, "_read_back", lambda r, s: [{"problem": "corrupted"}])
    got = av.confirm_assembly_variants(str(root), found["revision_token"])
    assert (got["ok"], got["code"]) == (False, "write_not_verified"), got
    assert rename_fixture.snapshot(root) == before


def test_the_read_back_sees_a_wrong_value(root):
    assert _confirm(root, SPEC)["ok"] is True
    wrong = [{"name": "FabA", "symbols": [{"reference": "R1", "fields": {"LCSC": "C0000"}}, {"reference": "R10", "dnp": True}]}]
    bad = av._read_back(root, av._normalise(wrong))
    assert {b.get("field", "dnp") for b in bad} == {"LCSC", "dnp"}


def test_a_failed_project_save_restores_the_sheets(root, monkeypatch):
    before = rename_fixture.snapshot(root)
    found = av.propose_assembly_variants(str(root), SPEC)

    def broken(data, path, verify=None):
        raise av.write_layer.WriteLayerError("verify_failed", "corrupted project write")

    monkeypatch.setattr(av.write_layer, "save_project", broken)
    got = av.confirm_assembly_variants(str(root), found["revision_token"])
    assert got["ok"] is False and got["written"] is False, got
    monkeypatch.undo()
    assert rename_fixture.snapshot(root) == before


# --- fail-open checklist (issue 418, coordinator follow-up) -------------------------------------


def _paths_of(sym):
    return [q for inst in av._kids(sym, "instances") for pr in av._kids(inst, "project") for q in av._kids(pr, "path")]


def test_every_unit_of_a_multi_unit_part_gets_the_variant_and_the_bom_lists_it_once(root, tmp_path):
    t = rename_fixture.tools()
    added = t["add_symbols"](str(root), [
        {"lib_id": "Amplifier_Operational:LM324", "x": 150, "y": 60, "ref": "U9", "value": "LM324", "unit": 1},
        {"lib_id": "Amplifier_Operational:LM324", "x": 150, "y": 90, "ref": "U9", "value": "LM324", "unit": 2}])
    assert added["status"] == "ok", added
    done = _confirm(root, [{"name": "FabA", "symbols": [{"reference": "U9", "fields": {"Value": "LM324DR"}, "dnp": True}]}])
    assert done["ok"] is True, done
    units = [s for s in rename_fixture.children(root, "symbol") if av.sheet_editing._ref(s) == "U9"]
    assert len(units) == 2
    for s in units:
        (p,) = _paths_of(s)
        assert av._variant_rows(p)["FabA"] == {"dnp": True, "fields": {"Value": "LM324DR"}}
    out = tmp_path / "u.csv"
    assert kicad_cli._run(["sch", "export", "bom", "--variant", "FabA", "--fields", "Reference,Value,${DNP}", "--group-by", "",
                           "--output", str(out), str(root)]).returncode == 0
    with out.open(encoding="utf-8-sig", newline="") as fh:
        rows = [r for r in csv.DictReader(fh) if r["Reference"] == "U9"]
    assert len(rows) == 1 and rows[0]["Value"] == "LM324DR" and rows[0]["DNP"].strip()


def test_a_sheet_used_twice_changes_only_the_addressed_instance(kicad_demo, tmp_path):
    root = kicad_demo("complex_hierarchy") / "complex_hierarchy.kicad_sch"
    before = _bom(root, tmp_path, None)
    assert {"C201", "C301"} <= set(before)
    done = _confirm(root, [{"name": "FabA", "symbols": [{"reference": "C201", "dnp": True}]}])
    assert done["ok"] is True, done
    a = _bom(root, tmp_path, "FabA")
    assert a["C201"]["DNP"].strip() and a["C301"] == before["C301"]
    assert _bom(root, tmp_path, None) == before


def test_a_sheet_in_a_subfolder_is_covered_with_and_without_root_sch(tmp_path):
    from boardproof import sheet_authoring
    from boardproof.toolsets import project as project_toolset

    root = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    (root.parent / "sub").mkdir()
    assert sheet_authoring.create_sheets(str(root), [{"file": "sub/a.kicad_sch"}])["status"] == "ok"
    placed = sheet_authoring.add_sheet_symbols(str(root), [{"file": "sub/a.kicad_sch", "name": "A", "x": 101.6, "y": 50.8,
                                                           "pins": [{"name": "P", "direction": "input"}]}])
    assert placed["status"] == "ok", placed
    sub = root.parent / "sub" / "a.kicad_sch"
    t = rename_fixture.tools()
    assert t["add_symbols"](str(sub), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R5", "value": "1k"}])["status"] == "ok"
    spec = [{"name": "FabA", "symbols": [{"reference": "R5", "fields": {"Value": "2k2"}}]}]
    assert av.propose_assembly_variants(str(sub), spec, root_sch=str(root))["ok"] is True
    found = av.propose_assembly_variants(str(sub), spec)
    assert found["ok"] is True, found
    assert av.confirm_assembly_variants(str(sub), found["revision_token"])["ok"] is True
    assert _bom(root, tmp_path, "FabA")["R5"]["Value"] == "2k2"
    assert _bom(root, tmp_path, None)["R5"]["Value"] == "1k"


def test_the_staged_check_refuses_a_change_to_a_symbol_not_addressed(root, monkeypatch):
    before = rename_fixture.snapshot(root)
    found = av.propose_assembly_variants(str(root), [{"name": "FabA", "symbols": [{"reference": "R1", "dnp": True}]}])
    real = av._apply

    def also_touch_r2(scan, spec):
        changed, plan = real(scan, spec)
        for _f, _sheet, sym, _p in scan["R2"]:
            av.write_layer.set_string(next(q for q in av._kids(sym, "property") if q.get_string(0) == "Value"), 1, "999")
        return changed, plan

    monkeypatch.setattr(av, "_apply", also_touch_r2)
    got = av.confirm_assembly_variants(str(root), found["revision_token"])
    assert (got["ok"], got["code"]) == (False, "write_not_verified"), got
    assert rename_fixture.snapshot(root) == before


def test_the_project_file_compare_refuses_a_wrong_registry(root, monkeypatch):
    before = rename_fixture.snapshot(root)
    found = av.propose_assembly_variants(str(root), SPEC)
    real_save = av.write_layer.save_project

    def save_tampered(data, path, verify=None):  # the file gets another registry than the compare expects
        data["schematic"]["variants"] = [{"name": "Tampered"}]
        return real_save(data, path, verify=verify)

    monkeypatch.setattr(av.write_layer, "save_project", save_tampered)
    got = av.confirm_assembly_variants(str(root), found["revision_token"])
    monkeypatch.undo()
    assert got["ok"] is False and got["code"] == "write_not_verified", got
    assert rename_fixture.snapshot(root) == before


# --- review round 1 (B1, F1-F3) -----------------------------------------------------------------

SExp = av.SExp
W = av.write_layer


def _edit_symbol(sheet: Path, ref: str, change) -> None:
    """Change the placed symbol ``ref`` of ``sheet`` through the write layer (test setup, as KiCad would have saved it)."""
    tree = W.load(sheet)
    sym = next(s for s in av._kids(tree, "symbol") if av.sheet_editing._ref(s) == ref)
    change(sym)
    W.save(tree, sheet)


def _variant_node(sheet: Path, ref: str, name: str):
    sym = next(s for s in rename_fixture.children(sheet, "symbol") if av.sheet_editing._ref(s) == ref)
    nodes = [n for p in _paths_of(sym) for n in av._kids(p, "variant") if any(x.get_string(0) == name for x in av._kids(n, "name"))]
    return nodes[0] if nodes else None


def _add_in_bom_no(root: Path) -> None:
    def change(sym):
        (p,) = _paths_of(sym)
        node = next(n for n in av._kids(p, "variant") if any(x.get_string(0) == "FabA" for x in av._kids(n, "name")))
        node.children.insert(1, SExp.list("in_bom", W.symbol("no")))  # right after name, before the fields, as KiCad orders it
    _edit_symbol(root, "R1", change)


def test_an_update_keeps_the_variant_children_the_tool_does_not_own(root):
    assert _confirm(root, SPEC)["ok"] is True
    _add_in_bom_no(root)
    assert _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R1", "fields": {"LCSC": "C4444"}}]}])["ok"] is True
    node = _variant_node(root, "R1", "FabA")
    tags = [c.name for c in node.children if not c.is_atom]
    assert "in_bom" in tags and tags.index("in_bom") < tags.index("field"), tags
    assert av._variant_rows(next(p for s in rename_fixture.children(root, "symbol") if av.sheet_editing._ref(s) == "R1"
                                 for p in _paths_of(s)))["FabA"]["fields"] == {"LCSC": "C4444", "Value": "22k"}


def test_a_reset_to_the_base_values_keeps_a_node_that_still_holds_in_bom(root):
    assert _confirm(root, SPEC)["ok"] is True
    _add_in_bom_no(root)
    assert _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R1", "fields": {"LCSC": "C1000", "Value": "10k"}}]}])["ok"] is True
    node = _variant_node(root, "R1", "FabA")
    assert node is not None and [c.name for c in node.children if not c.is_atom] == ["name", "in_bom"]


@pytest.mark.parametrize(("version", "listed"), [(20231120, True), (20260306, False)])
def test_in_bom_no_of_a_variant_as_kicad_cli_reads_it_in_each_file_version(root, tmp_path, version, listed):
    """F3, measured: below 20260306 the parser reads a variant's (in_bom no) as "excluded from BOM: no" (sch_io_kicad_sexpr_parser.cpp,
    T_in_bom), the inverse of the token name. The tool keeps the child as written, does not change the version, and proves its edit in both."""
    tree = W.load(root)
    W.set_number(tree.find_children("version")[0], 0, version)
    W.save(tree, root)
    assert _confirm(root, SPEC)["ok"] is True
    _add_in_bom_no(root)
    done = _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R1", "fields": {"LCSC": "C5555"}}]}])
    assert done["ok"] is True, done
    assert _variant_node(root, "R1", "FabA").find_children("in_bom")
    assert W.load(root).find_children("version")[0].get_int(0) == version
    assert ("R1" in _bom(root, tmp_path, "FabA")) is listed


def test_a_part_kept_out_of_the_bom_is_read_back_from_the_netlist(root):
    assert rename_fixture.tools()["set_symbol_flags"](str(root), [{"reference": "R1", "in_bom": False}])["ok"] is True
    done = _confirm(root, SPEC)
    assert done["ok"] is True, done

    def mismatches(**asked):
        return av._read_back_bom(root, [{"name": "FabA", "symbols": [{"reference": "R1", "fields": {}, **asked}]}])

    assert mismatches(fields={"LCSC": "C2222", "Value": "22k", "Description": "Resistor"}, dnp=False) == []
    assert mismatches(fields={"LCSC": "C1000"}) == [{"variant": "FabA", "reference": "R1", "field": "LCSC", "expected": "C1000", "read": "C2222"}]
    assert [m["dnp_expected"] for m in mismatches(dnp=True)] == [True]
    assert av._read_back_bom(root, [{"name": "FabA", "symbols": [{"reference": "R99", "fields": {}}]}])[0]["problem"] == "not in the kicad-cli BOM"


def test_a_field_named_like_a_flag_is_not_the_flag(root):
    """KiCad's netlist writes both as a property of the part; only the flag has no value."""
    t = rename_fixture.tools()
    assert t["set_properties"](str(root), [{"reference": "R1", "set": {"dnp": ""}}])["status"] == "ok"
    assert t["set_symbol_flags"](str(root), [{"reference": "R1", "in_bom": False}])["ok"] is True
    edit = {"reference": "R1", "dnp": False, "fields": {"LCSC": "C2222"}}
    done = _confirm(root, [{"name": "FabA", "symbols": [edit]}])
    assert done["ok"] is True, done
    wrong = av._read_back_bom(root, [{"name": "FabA", "symbols": [{**edit, "dnp": True}]}])
    assert [m["dnp_expected"] for m in wrong] == [True]


def test_what_the_netlist_says_of_parts_out_of_the_bom(tmp_path, monkeypatch):
    out = '(property (name "exclude_from_bom"))'
    comps = {
        "R1": out,  # the variant changes nothing
        "R2": out + '(property (name "dnp")) (variants (variant (name "V") (property (name "dnp") (value "0"))))',
        "R3": '(property (name "exclude_from_bom") (value "")) (property (name "dnp"))',  # a field of that name, so in the BOM
        "R4": '(variants (variant (name "V") (property (name "exclude_from_bom") (value "1")) (fields (field (name "Value") "2k"))))',
        "R5": out + '(variants (variant (name "V") (property (name "exclude_from_bom") (value "0"))))',
    }
    parts = "".join(f'(comp (ref "{ref}") (value "1k") {text})' for ref, text in [*comps.items(), ("R6", out), ("R6", out)])
    netlist = W.parse_string(f'(export (variants (variant (name "V"))) (components {parts}))')
    monkeypatch.setattr(av.kicad_cli, "export_netlist", lambda *_a: None)
    monkeypatch.setattr(av.write_layer, "load", lambda _path: netlist)
    assert av._left_out_of_bom(tmp_path / "p", tmp_path) == {
        ("V", "R1"): {"Value": "1k", "DNP": ""}, ("V", "R2"): {"Value": "1k", "DNP": ""}, ("V", "R4"): {"Value": "2k", "DNP": ""}}


def test_a_sub_sheet_edit_after_the_proposal_is_drift(root):
    found = av.propose_assembly_variants(str(root), SPEC)
    t = rename_fixture.tools()
    assert t["set_properties"](str(root.parent / "sub.kicad_sch"), [{"reference": "R3", "set": {"MPN": "X"}}], root_sch=str(root))["status"] == "ok"
    before = rename_fixture.snapshot(root)
    got = av.confirm_assembly_variants(str(root), found["revision_token"])
    assert got["ok"] is False and got["reason"].startswith("drift_detected"), got
    assert rename_fixture.snapshot(root) == before


def test_a_project_file_edit_after_the_proposal_is_drift(root):
    found = av.propose_assembly_variants(str(root), SPEC)
    pro = root.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["schematic"]["variants"] = [{"name": "Elsewhere"}]
    W.save_project(data, pro)
    before = rename_fixture.snapshot(root)
    got = av.confirm_assembly_variants(str(root), found["revision_token"])
    assert got["ok"] is False and got["reason"].startswith("drift_detected"), got
    assert rename_fixture.snapshot(root) == before


def test_a_stale_instance_path_of_another_project_is_left_untouched(root):
    stale = "/00000000-0000-0000-0000-0000000000aa"

    def add_stale(sym):
        (inst,) = av._kids(sym, "instances")
        inst.children.append(SExp.list("project", W.string("other"), SExp.list(
            "path", W.string(stale), SExp.list("reference", W.string("R1")), SExp.list("unit", W.number(1)))))
    _edit_symbol(root, "R1", add_stale)
    assert _confirm(root, SPEC)["ok"] is True
    sym = next(s for s in rename_fixture.children(root, "symbol") if av.sheet_editing._ref(s) == "R1")
    paths = {p.get_string(0): p for p in _paths_of(sym)}
    assert not av._kids(paths[stale], "variant")
    assert len([p for k, p in paths.items() if k != stale and av._kids(p, "variant")]) == 1


def test_confirming_the_same_spec_twice_writes_no_sheet(root):
    assert _confirm(root, SPEC)["ok"] is True
    sheets = {k: v for k, v in rename_fixture.snapshot(root).items() if k.endswith(".kicad_sch")}
    again = _confirm(root, SPEC)
    assert again["ok"] is True, again
    assert again["written_files"] == [root.with_suffix(".kicad_pro").name], again["written_files"]
    assert {k: v for k, v in rename_fixture.snapshot(root).items() if k.endswith(".kicad_sch")} == sheets

