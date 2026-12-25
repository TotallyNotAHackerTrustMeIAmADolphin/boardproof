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
