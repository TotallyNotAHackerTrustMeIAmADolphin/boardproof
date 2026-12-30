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
    with kicad_cli.sheets_asked_by_the_caller():  # kicad-cli as the reference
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
    with kicad_cli.sheets_asked_by_the_caller():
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
    with kicad_cli.sheets_asked_by_the_caller():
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


def test_a_part_kept_out_of_the_bom_is_read_back(root):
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
    """An empty user field named dnp, on a part out of the BOM."""
    t = rename_fixture.tools()
    assert t["set_properties"](str(root), [{"reference": "R1", "set": {"dnp": ""}}])["status"] == "ok"
    assert t["set_symbol_flags"](str(root), [{"reference": "R1", "in_bom": False}])["ok"] is True
    edit = {"reference": "R1", "dnp": False, "fields": {"LCSC": "C2222"}}
    done = _confirm(root, [{"name": "FabA", "symbols": [edit]}])
    assert done["ok"] is True, done
    wrong = av._read_back_bom(root, [{"name": "FabA", "symbols": [{**edit, "dnp": True}]}])
    assert [m["dnp_expected"] for m in wrong] == [True]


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



# --- issue 697: the flag is not the text of a field, and a sheet's variant counts -----------------


def _dnp_of(root: Path, *rows: tuple[str, bool]) -> list[str]:
    """The references whose DNP the read-back of variant FabA takes to differ from what is given."""
    spec = [{"name": "FabA", "symbols": [{"reference": r, "dnp": d, "fields": {}} for r, d in rows]}]
    return [m["reference"] for m in av._read_back(root, spec)]


def test_a_user_field_named_dnp_is_not_read_as_the_dnp_flag(root):
    t = rename_fixture.tools()
    assert t["set_properties"](str(root), [{"reference": "R1", "set": {"DNP": "x"}}, {"reference": "R2", "set": {"dnp": ""}}])["status"] == "ok"
    done = _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R1", "dnp": False, "fields": {"DNP": "y"}}, {"reference": "R2", "dnp": True}]}])
    assert done["ok"] is True, done
    assert _dnp_of(root, ("R1", False), ("R2", True)) == []
    assert _dnp_of(root, ("R1", True), ("R2", False)) == ["R1", "R2"]


def test_a_part_out_of_the_bom_under_a_dnp_sheet_that_the_variant_fits_is_read_as_fitted(root):
    assert rename_fixture.tools()["set_symbol_flags"](str(root.parent / "sub.kicad_sch"), [{"reference": "R3", "in_bom": False}], root_sch=str(root))["ok"]
    tree = W.load(root)
    (sheet,) = av._kids(tree, "sheet")
    (flag,) = av._kids(sheet, "dnp")
    sheet.children[sheet.children.index(flag)] = SExp.list("dnp", W.symbol("yes"))
    (path,) = sheet.find_children("instances")[0].find_children("project")[0].find_children("path")
    path.children.append(SExp.list("variant", SExp.list("name", W.string("FabA")), SExp.list("dnp", W.symbol("no"))))
    W.save(tree, root)
    done = _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R3", "dnp": False}]}])
    assert done["ok"] is True, done
    assert _dnp_of(root, ("R3", True)) == ["R3"]


def test_a_part_off_the_board_and_out_of_the_bom_with_an_escape_in_its_value_is_read_back(root):
    t = rename_fixture.tools()
    assert t["set_symbol_flags"](str(root), [{"reference": "R2", "in_bom": False}])["ok"] is True
    flagged = t["set_symbol_flags"](str(root), [{"reference": "R2", "on_board": False}], allow_connectivity_change=True)
    assert flagged["ok"] is True, flagged
    done = _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R2", "dnp": True, "fields": {"Value": "a{slash}b"}}]}])
    assert done["ok"] is True, done


def test_fitted_is_not_taken_as_read_for_a_reference_that_two_parts_hold(root):
    sub = root.parent / "sub.kicad_sch"
    tree = W.load(sub)
    sym = next(s for s in av._kids(tree, "symbol") if av.sheet_editing._ref(s) == "R3")
    W.set_string(next(q for q in av._kids(sym, "property") if q.get_string(0) == "Reference"), 1, "R1")
    for path in _paths_of(sym):
        W.set_string(path.find_children("reference")[0], 0, "R1")
    (flag,) = av._kids(sym, "dnp")
    sym.children[sym.children.index(flag)] = SExp.list("dnp", W.symbol("yes"))
    W.save(tree, sub)
    assert _dnp_of(root, ("R1", False)) == ["R1"]


def _set_child(node, tag: str, value: str) -> None:
    (flag,) = av._kids(node, tag)
    node.children[node.children.index(flag)] = SExp.list(tag, W.symbol(value))


@pytest.mark.parametrize("in_bom", [True, False])
def test_a_multi_unit_part_with_one_unit_under_a_dnp_sheet_is_not_fitted(root, in_bom):
    t = rename_fixture.tools()
    for sheet, unit in ((root, 1), (root.parent / "sub.kicad_sch", 2)):
        added = t["add_symbols"](str(sheet), [{"lib_id": "Amplifier_Operational:LM324", "x": 152.4, "y": 60.96, "ref": "U9", "value": "LM324",
                                               "unit": unit, "in_bom": in_bom}])
        assert added["status"] == "ok", added
    tree = W.load(root)
    _set_child(av._kids(tree, "sheet")[0], "dnp", "yes")
    W.save(tree, root)
    before = rename_fixture.snapshot(root)
    got = _confirm(root, [{"name": "FabA", "symbols": [{"reference": "U9", "dnp": False, "fields": {"Value": "LM324DR"}}]}])
    assert (got["ok"], got["code"]) == (False, "write_not_verified"), got
    assert [(m["reference"], m["placed_units_that_differ"], m["placed_units"]) for m in got["mismatches"]] == [("U9", 1, 2)]
    assert rename_fixture.snapshot(root) == before


def test_a_stale_instance_path_is_not_a_second_part(root):
    def add_stale(sym):
        inst = av._kids(sym, "instances")[0]
        (proj,) = av._kids(inst, "project")
        (live,) = av._kids(proj, "path")
        stale = "/".join(live.get_string(0).split("/")[:2]) + "/00000000-0000-0000-0000-0000000000bb"
        proj.children.append(SExp.list("path", W.string(stale), SExp.list("reference", W.string("R3")), SExp.list("unit", W.number(1))))

    _edit_symbol(root.parent / "sub.kicad_sch", "R3", add_stale)
    done = _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R3", "dnp": False, "fields": {"Value": "3k"}}]}])
    assert done["ok"] is True, done


def test_a_linked_sub_sheet_is_copied_as_kicad_reads_it(root):
    sub = root.parent / "sub.kicad_sch"
    assert rename_fixture.tools()["set_symbol_flags"](str(sub), [{"reference": "R3", "in_bom": False}], root_sch=str(root))["ok"] is True
    (root.parent / "real").mkdir()
    sub.rename(root.parent / "real" / "x.kicad_sch")
    sub.symlink_to(Path("real") / "x.kicad_sch")
    assert _dnp_of(root, ("R3", False)) == []


@pytest.mark.parametrize("where", ["sheet", "variant"])
def test_parts_a_sheet_or_an_old_variant_keeps_out_of_the_bom_are_read_back(root, where):
    """Below file version 20260306 KiCad reads a variant's (in_bom yes) as "excluded from the BOM"."""
    tree = W.load(root)
    if where == "sheet":
        _set_child(av._kids(tree, "sheet")[0], "in_bom", "no")
        ref = "R3"
    else:
        W.set_number(tree.find_children("version")[0], 0, 20231120)
        sym = next(s for s in av._kids(tree, "symbol") if av.sheet_editing._ref(s) == "R1")
        (p,) = _paths_of(sym)
        p.children.append(SExp.list("variant", SExp.list("name", W.string("FabA")), SExp.list("in_bom", W.symbol("yes"))))
        ref = "R1"
    W.save(tree, root)
    done = _confirm(root, [{"name": "FabA", "symbols": [{"reference": ref, "dnp": True}]}])
    assert done["ok"] is True, done


def test_sheets_that_cannot_be_copied_leave_dnp_not_checked_and_restore_every_file(root, monkeypatch):
    before = rename_fixture.snapshot(root)
    real = av.sheet_tree.copy_as_kicad_reads

    def refuse(sheet, folder, *a):
        if folder.name == "as-read":  # the BOM copy of the read-back; the question before the write copies too (issue 829)
            raise av.sheet_tree.SheetsNotWhole("a sheet climbs above the top folder")
        return real(sheet, folder, *a)

    monkeypatch.setattr(av.sheet_tree, "copy_as_kicad_reads", refuse)
    got = _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R1", "dnp": True}]}])
    assert (got["ok"], got["code"]) == (False, "write_not_verified") and "not checked" in got["reason"], got
    assert rename_fixture.snapshot(root) == before


def test_fitted_is_not_taken_as_read_beside_a_unit_without_an_instance_entry(root):
    def drop_entry(sym):
        W.set_string(next(q for q in av._kids(sym, "property") if q.get_string(0) == "Reference"), 1, "R1")
        sym.children.remove(av._kids(sym, "instances")[0])

    _edit_symbol(root.parent / "sub.kicad_sch", "R3", drop_entry)
    assert _dnp_of(root, ("R1", False)) == ["R1"]


# --- issue 732: list_assembly_variants reads DNP and variants of sheet symbols -------------------


def _sheet_variant(sheet_node, name: str, dnp: str) -> None:
    (path,) = sheet_node.find_children("instances")[0].find_children("project")[0].find_children("path")
    path.children.append(SExp.list("variant", SExp.list("name", W.string(name)), SExp.list("dnp", W.symbol(dnp))))


def test_list_reads_sheet_symbol_dnp_sheet_variant_and_nested_sheets(root):
    t = rename_fixture.tools()
    sub = root.parent / "sub.kicad_sch"
    assert t["create_sheets"](str(root), [{"file": "inner.kicad_sch"}])["status"] == "ok"
    placed = t["add_sheet_symbols"](
        str(sub),
        [{"file": "inner.kicad_sch", "name": "Inner", "x": 121.92, "y": 50.8,
          "pins": [{"name": "P", "direction": "input"}]}],
        root_sch=str(root),
    )
    assert placed["status"] == "ok", placed
    inner = root.parent / "inner.kicad_sch"
    assert t["add_symbols"](str(inner), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R20", "value": "1k"}])["status"] == "ok"

    # Register FabA and FabB; give R10 a field override only, R20 a FabB dnp=no override (still under DNP Sub/Inner),
    # and R3 its own base dnp=yes. Sub is DNP in base and fitted in FabA; Inner is DNP in base and variants.
    assert _confirm(root, [
        {"name": "FabA", "symbols": [{"reference": "R10", "fields": {"Value": "1k1"}}]},
        {"name": "FabB", "symbols": [{"reference": "R20", "dnp": False}]},
    ])["ok"] is True

    tree = W.load(root)
    sub_node = av._kids(tree, "sheet")[0]
    _set_child(sub_node, "dnp", "yes")
    _sheet_variant(sub_node, "FabA", "no")
    W.save(tree, root)

    st = W.load(sub)
    _set_child(av._kids(st, "sheet")[0], "dnp", "yes")
    _set_child(next(s for s in av._kids(st, "symbol") if av.sheet_editing._ref(s) == "R3"), "dnp", "yes")
    W.save(st, sub)

    it = W.load(inner)
    r20 = next(s for s in av._kids(it, "symbol") if av.sheet_editing._ref(s) == "R20")
    (r20_path,) = _paths_of(r20)
    r20_path.children.append(SExp.list("variant", SExp.list("name", W.string("FabB")), SExp.list("dnp", W.symbol("no"))))
    W.save(it, inner)

    got = av.list_assembly_variants(str(root))
    assert got["ok"] is True and got["dnp_unknown"] == [], got
    by_name = {v["name"]: {r["reference"]: r for r in v["symbols"]} for v in got["variants"]}

    # FabA fits Sub (not Inner): R10 is fitted despite no dnp entry of its own; R3 stays DNP (own flag); R20 stays DNP (Inner).
    assert by_name["FabA"]["R10"]["dnp"] is False and by_name["FabA"]["R10"]["fields"] == {"Value": "1k1"}
    assert "R3" not in by_name["FabA"] or by_name["FabA"]["R3"]["dnp"] is True
    assert "R20" not in by_name["FabA"] or by_name["FabA"]["R20"]["dnp"] is True
    # FabB does NOT fit Sub or Inner: R20's own dnp=no cannot override the DNP ancestor sheets.
    assert by_name["FabB"]["R20"]["dnp"] is True


def test_list_reports_incomplete_when_dnp_cannot_be_told(root, monkeypatch):
    assert _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R1", "dnp": True}]}])["ok"] is True

    def refuse(*_a):
        raise av.sheet_tree.SheetsNotWhole("a sheet climbs above the top folder")

    monkeypatch.setattr(av.sheet_tree, "copy_as_kicad_reads", refuse)
    got = av.list_assembly_variants(str(root))
    assert got["status"] == "incomplete", got
    refs = {u["reference"] for u in got["dnp_unknown"]}
    assert {"R1", "R2", "R3", "R10"} <= refs, got
    fab_a = next(v for v in got["variants"] if v["name"] == "FabA")
    assert next(r for r in fab_a["symbols"] if r["reference"] == "R1")["dnp"] is None


def test_list_reports_incomplete_for_split_multi_unit_and_missing_instance(root):
    t = rename_fixture.tools()
    for sheet, unit in ((root, 1), (root.parent / "sub.kicad_sch", 2)):
        assert t["add_symbols"](str(sheet), [
            {"lib_id": "Amplifier_Operational:LM324", "x": 152.4, "y": 60.96, "ref": "U9", "value": "LM324", "unit": unit}
        ])["status"] == "ok"
    tree = W.load(root)
    _set_child(av._kids(tree, "sheet")[0], "dnp", "yes")
    W.save(tree, root)

    def drop_entry(sym):
        sym.children.remove(av._kids(sym, "instances")[0])

    _edit_symbol(root.parent / "sub.kicad_sch", "R3", drop_entry)

    got = av.list_assembly_variants(str(root))
    assert got["status"] == "incomplete", got
    unknown_refs = {u["reference"] for u in got["dnp_unknown"]}
    assert {"U9", "R3"} <= unknown_refs, got


def test_list_reports_incomplete_when_kicad_cli_fails(root, monkeypatch):
    assert _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R1", "dnp": True}]}])["ok"] is True

    def fail(*_a, **_k):
        raise kicad_cli.KicadCliError("kicad-cli timed out after 300s")

    monkeypatch.setattr(kicad_cli, "_run", fail)
    got = av.list_assembly_variants(str(root))
    assert got["status"] == "incomplete", got
    assert any("timed out" in r for r in got["incomplete_reasons"]), got
    unknown_pairs = {(u["variant"], u["reference"]) for u in got["dnp_unknown"]}
    for v in (None, "FabA"):
        for ref in ("R1", "R2", "R3", "R10"):
            assert (v, ref) in unknown_pairs, got


def test_list_names_uninstanced_symbol_when_copy_fails(root, monkeypatch):
    def drop_entry(sym):
        sym.children.remove(av._kids(sym, "instances")[0])

    _edit_symbol(root.parent / "sub.kicad_sch", "R3", drop_entry)

    def refuse(*_a):
        raise av.sheet_tree.SheetsNotWhole("a sheet climbs above the top folder")

    monkeypatch.setattr(av.sheet_tree, "copy_as_kicad_reads", refuse)
    got = av.list_assembly_variants(str(root))
    assert got["status"] == "incomplete", got
    assert "R3" in {u["reference"] for u in got["dnp_unknown"]}, got


def test_list_reports_incomplete_when_multi_unit_field_overrides_differ(root):
    t = rename_fixture.tools()
    for unit in (1, 2):
        assert t["add_symbols"](str(root), [
            {"lib_id": "Amplifier_Operational:LM324", "x": 152.4, "y": 60.96 + (unit - 1) * 30.48,
             "ref": "U9", "value": "LM324", "unit": unit}
        ])["status"] == "ok"
    assert _confirm(root, [{"name": "FabA", "symbols": [{"reference": "U9", "fields": {"Value": "LM324A"}}]}])["ok"] is True

    tree = W.load(root)
    u9s = [s for s in av._kids(tree, "symbol") if av.sheet_editing._ref(s) == "U9"]
    assert len(u9s) == 2
    (_p1,) = _paths_of(u9s[1])
    v1 = next(v for v in av._kids(_p1, "variant") if any(x.get_string(0) == "FabA" for x in av._kids(v, "name")))
    f1 = next(f for f in av._kids(v1, "field") if any(x.get_string(0) == "Value" for x in av._kids(f, "name")))
    W.set_string(next(x for x in av._kids(f1, "value")), 0, "LM324B")
    W.save(tree, root)

    got = av.list_assembly_variants(str(root))
    assert got["status"] == "incomplete", got
    assert any("U9" in r and "FabA" in r for r in got["incomplete_reasons"]), got




def test_list_names_a_variant_that_only_a_sheet_symbol_has(root):
    """Issue 764: kicad-cli applies such a variant to every part on the sheet; the list left it out."""
    tree = W.load(root)
    _sheet_variant(av._kids(tree, "sheet")[0], "OnlySheet", "yes")
    W.save(tree, root)

    got = av.list_assembly_variants(str(root))
    variant = next((v for v in got["variants"] if v["name"] == "OnlySheet"), None)
    assert variant is not None and variant["in_project_file"] is False, got
    assert {r["reference"]: r["dnp"] for r in variant["symbols"]} == {"R3": True, "R10": True}, got

    clash = av.propose_assembly_variants(str(root), [{"name": "onlysheet", "symbols": [{"reference": "R1", "dnp": True}]}])
    assert clash["ok"] is False and clash["code"] == "variant_name_case", clash


def test_list_is_incomplete_when_the_scratch_copy_cannot_be_written(root, monkeypatch):
    def refuse(*_a):
        raise W.WriteLayerError("parse_check_failed", "the copy was refused")

    monkeypatch.setattr(av, "_bom_copy", refuse)
    got = av.list_assembly_variants(str(root))
    assert got["status"] == "incomplete" and any("refused" in r for r in got["incomplete_reasons"]), got
    assert "R1" in {u["reference"] for u in got["dnp_unknown"]}, got


def test_a_stale_reference_property_is_not_reported_as_a_part(root):
    """The instance entry names the part (R3); the property text of the symbol is only shown."""
    def stale(sym):
        W.set_string(next(p for p in av._kids(sym, "property") if p.get_string(0) == "Reference"), 1, "R99")

    _edit_symbol(root.parent / "sub.kicad_sch", "R3", stale)
    got = av.list_assembly_variants(str(root))
    assert got["ok"] is True and got["dnp_unknown"] == [] and got["status"] != "incomplete", got


def test_list_is_incomplete_when_the_units_of_a_part_override_a_field_differently(root):
    t = rename_fixture.tools()
    assert t["add_symbols"](str(root), [
        {"lib_id": "Amplifier_Operational:LM324", "x": 152.4, "y": 60.96, "ref": "U9", "value": "LM324", "unit": 1},
        {"lib_id": "Amplifier_Operational:LM324", "x": 152.4, "y": 91.44, "ref": "U9", "value": "LM324", "unit": 2},
    ])["status"] == "ok"
    tree = W.load(root)
    units = [s for s in av._kids(tree, "symbol") if av.sheet_editing._ref(s) == "U9"]
    for sym, value in zip(units, ("A", "B"), strict=True):
        (path,) = _paths_of(sym)
        path.children.append(SExp.list("variant", SExp.list("name", W.string("FabA")),
                                       SExp.list("field", SExp.list("name", W.string("Value")), SExp.list("value", W.string(value)))))
    W.save(tree, root)

    got = av.list_assembly_variants(str(root))
    assert got["status"] == "incomplete" and any("differing field" in r for r in got["incomplete_reasons"]), got


def test_a_later_failed_export_leaves_no_state_of_an_earlier_one(root, monkeypatch):
    tree = W.load(root)
    for name in ("FabA", "FabB"):
        _sheet_variant(av._kids(tree, "sheet")[0], name, "yes")
    W.save(tree, root)
    real, calls = av._bom, []

    def fail_the_last(*a):
        calls.append(1)
        if len(calls) == 4:  # all rows, default, FabA, then FabB
            raise av.SheetAuthoringError("write_not_verified", "the export failed")
        return real(*a)

    monkeypatch.setattr(av, "_bom", fail_the_last)
    got = av.list_assembly_variants(str(root))
    assert got["status"] == "incomplete" and [v["symbols"] for v in got["variants"]] == [[], []], got
