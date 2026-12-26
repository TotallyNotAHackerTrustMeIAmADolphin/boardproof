"""Assembly variants on the board (issue 421): footprint variant nodes, the board's variant list, pos --variant proof."""

from __future__ import annotations

import csv
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import assembly_variants as av
from boardproof import kicad_cli, write_layer
from tests import rename_fixture

pytestmark = pytest.mark.skipif(not kicad_cli.find_kicad_cli(), reason="kicad-cli needed")

_FP = ('(footprint "Resistor_SMD:R_0603" (layer "F.Cu") (uuid "{uuid}") (at {x} 20)'
       ' (property "Reference" "{ref}" (at 0 -1.5 0) (layer "F.SilkS") (uuid "{uuid}1") (effects (font (size 1 1) (thickness 0.15))))'
       ' (property "Value" "{val}" (at 0 1.5 0) (layer "F.Fab") (uuid "{uuid}2") (effects (font (size 1 1) (thickness 0.15))))'
       ' (attr smd))')
# R2 is left off the board on purpose (a symbol without a footprint on the board)
_PARTS = [("R1", "10k", 10), ("R3", "2k", 20), ("R10", "1k", 30)]


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    root = rename_fixture.build(tmp_path_factory.mktemp("bvariants"))
    t = rename_fixture.tools()
    assert t["set_properties"](str(root), [{"reference": "R1", "set": {"LCSC": "C1000"}}])["status"] == "ok"
    pcb = root.with_suffix(".kicad_pcb")
    board = write_layer.load(pcb)
    for i, (ref, val, x) in enumerate(_PARTS):
        uuid = f"00000000-0000-4000-8000-00000000000{i}"
        board.children.append(parse_string(_FP.format(uuid=uuid[:-1] + str(i), ref=ref, val=val, x=x)))
    write_layer.save(board, pcb)
    return root


@pytest.fixture
def root(template, tmp_path):
    return rename_fixture.copy_of(template, tmp_path / "p")


SPEC = [
    {"name": "FabA", "description": "first fab", "symbols": [
        {"reference": "R1", "fields": {"Value": "22k"}},
        {"reference": "R3", "dnp": True}]},
    {"name": "FabB", "symbols": [{"reference": "R10", "dnp": True}]},
]


def _pos(root: Path, tmp: Path, variant: str | None) -> str:
    out = tmp / f"pos-{variant}.csv"
    args = ["pcb", "export", "pos", "--format", "csv", "--units", "mm", "--exclude-dnp", "--output", str(out),
            str(root.with_suffix(".kicad_pcb"))]
    if variant:
        args[3:3] = ["--variant", variant]
    assert kicad_cli._run(args).returncode == 0
    return out.read_text(encoding="utf-8-sig")


def _refs(text: str) -> set[str]:
    return {r["Ref"] for r in csv.DictReader(text.splitlines())}


def _confirm(root, spec):
    found = av.propose_assembly_variants(str(root), spec)
    assert found["ok"] is True, found
    return av.confirm_assembly_variants(str(root), found["revision_token"])


def test_pos_per_variant_leaves_out_its_dnp_parts_and_the_default_is_unchanged(root, tmp_path):
    before = _pos(root, tmp_path, None)
    done = _confirm(root, SPEC)
    assert done["ok"] is True, done
    assert root.with_suffix(".kicad_pcb").name in done["written_files"]
    assert _refs(_pos(root, tmp_path, "FabA")) == {"R1", "R10"}
    assert _refs(_pos(root, tmp_path, "FabB")) == {"R1", "R3"}
    assert _pos(root, tmp_path, None) == before
    board = write_layer.load(root.with_suffix(".kicad_pcb"))
    names = [v.find("name").get_string(0) for v in board.find("variants").find_children("variant")]
    assert names == ["FabA", "FabB"]


def test_a_reference_without_a_footprint_is_a_finding_not_a_silent_pass(root):
    done = _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R2", "dnp": True}]}])
    assert done["ok"] is True and done["status"] == "differs", done
    assert done["board_findings"] == [{"variant": "FabA", "reference": "R2", "problem": "no footprint on the board"}]


def test_list_reports_when_board_and_schematic_disagree(root, tmp_path):
    pcb = root.with_suffix(".kicad_pcb")
    assert _confirm(root, SPEC)["status"] == "ok"
    assert av.list_assembly_variants(str(root))["status"] == "ok"
    shutil.move(pcb, tmp_path / "away.kicad_pcb")  # the schematic changes while the board is not there
    assert _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R10", "dnp": True}]}])["ok"] is True
    shutil.move(tmp_path / "away.kicad_pcb", pcb)
    got = av.list_assembly_variants(str(root))
    assert got["status"] == "differs", got
    assert {"variant": "FabA", "reference": "R10", "schematic_dnp": True, "board_dnp": False} in got["board_findings"]


def test_a_wrong_pos_read_back_restores_every_file(root, monkeypatch):
    snap = rename_fixture.snapshot(root)
    monkeypatch.setattr(av, "_pos_rows", lambda *_a, **_k: {r: {"Ref": r, "Val": "x"} for r in ("R1", "R3", "R10")})
    done = _confirm(root, SPEC)
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert rename_fixture.snapshot(root) == snap


@pytest.mark.parametrize("with_prl", [True, False])
def test_the_pos_proof_leaves_the_user_folder_alone(root, with_prl):
    prl = root.with_suffix(".kicad_prl")
    prl.unlink(missing_ok=True)
    if with_prl:  # a minimal user .kicad_prl (viewer state JSON, not a hand-edit type); kicad-cli rewrites it
        prl.write_text('{"meta": {"filename": "demo.kicad_prl", "version": 3}}\n', encoding="utf-8")
    before = rename_fixture.snapshot(root)
    done = _confirm(root, SPEC)
    assert done["ok"] is True, done
    after = rename_fixture.snapshot(root)
    assert set(after) == set(before)
    assert {k for k in after if after[k] != before[k]} == set(done["written_files"])


def test_a_changed_default_position_file_is_refused(root, monkeypatch):
    real, calls = av._pos_text, []

    def fake(pcb, variant, scratch):
        text = real(pcb, variant, scratch)
        calls.append(variant)
        return text + "extra" if variant is None and calls.count(None) == 2 else text
    monkeypatch.setattr(av, "_pos_text", fake)
    snap = rename_fixture.snapshot(root)
    done = _confirm(root, SPEC)
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert {"variant": None, "problem": "the default position file changed"} in done["mismatches"]
    assert rename_fixture.snapshot(root) == snap


def test_a_value_override_is_read_back_from_the_position_file(root, tmp_path, monkeypatch):
    rows = {r["Ref"]: r for r in csv.DictReader(_pos(root, tmp_path, None).splitlines())}
    assert _confirm(root, SPEC)["ok"] is True
    a = {r["Ref"]: r for r in csv.DictReader(_pos(root, tmp_path, "FabA").splitlines())}
    assert (rows["R1"]["Val"], a["R1"]["Val"]) == ("10k", "22k")
    fresh = rename_fixture.copy_of(root, tmp_path / "q")
    real = av._pos_rows
    monkeypatch.setattr(av, "_pos_rows", lambda *a_, **k: {r: {**row, "Val": "10k"} for r, row in real(*a_, **k).items()})
    done = _confirm(fresh, SPEC)
    assert done["ok"] is False and any(m.get("field") == "Value" for m in done["mismatches"]), done


def test_a_board_only_base_dnp_is_its_own_finding_not_a_variant_one(root):
    pcb = root.with_suffix(".kicad_pcb")
    board = write_layer.load(pcb)
    fp = next(f for f in board.find_children("footprint") if any(p.get_string(1) == "R10" for p in f.find_children("property")))
    fp.children[fp.children.index(fp.find("attr"))] = parse_string("(attr smd dnp)")
    write_layer.save(board, pcb)
    assert _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R10", "dnp": False}]}])["ok"] is True
    got = av.list_assembly_variants(str(root))
    problems = [f for f in got["board_findings"] if f.get("reference") == "R10"]
    assert problems == [{"reference": "R10", "problem": "base DNP differs between board and schematic", "schematic_dnp": False,
                         "board_dnp": True}], got


def test_the_board_takes_part_in_the_drift_guard(root):
    found = av.propose_assembly_variants(str(root), SPEC)
    board = write_layer.load(root.with_suffix(".kicad_pcb"))
    board.children.append(parse_string('(property "x" "y")'))
    write_layer.save(board, root.with_suffix(".kicad_pcb"))
    done = av.confirm_assembly_variants(str(root), found["revision_token"])
    assert done["ok"] is False and "drift" in (done.get("code", "") + done.get("reason", "")), done


def test_list_board_comparison_uses_sheet_dnp_and_sheet_variant(root):
    # Register FabA with R1 override only (R3 and R10 have no symbol variant entries of their own).
    assert _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R1", "fields": {"Value": "22k"}}]}])["ok"] is True
    tree = write_layer.load(root)
    sub_node = av._kids(tree, "sheet")[0]
    flag = av._kids(sub_node, "dnp")[0]
    sub_node.children[sub_node.children.index(flag)] = av.SExp.list("dnp", write_layer.symbol("yes"))
    (path,) = sub_node.find_children("instances")[0].find_children("project")[0].find_children("path")
    path.children.append(av.SExp.list("variant", av.SExp.list("name", write_layer.string("FabA")),
                                      av.SExp.list("dnp", write_layer.symbol("no"))))
    write_layer.save(tree, root)

    got = av.list_assembly_variants(str(root))
    assert got["status"] == "differs", got
    # FOLLOW-UP #2: R3 and R10 have no symbol variant entry of their own, yet appear in FabA because Sub's variant fits them.
    fab_a = {r["reference"]: r for r in next(v for v in got["variants"] if v["name"] == "FabA")["symbols"]}
    assert fab_a["R3"] == {"reference": "R3", "dnp": False, "fields": {}}
    assert fab_a["R10"] == {"reference": "R10", "dnp": False, "fields": {}}
    # In schematic: R3 and R10 are DNP in base (from Sub) and fitted in FabA (from Sub's variant).
    # On board: R3 and R10 are fitted in base and fitted in FabA -> base DNP differs for both, FabA does not differ.
    base_diffs = {(f["reference"], f["schematic_dnp"], f["board_dnp"]) for f in got["board_findings"]
                  if f.get("problem") == "base DNP differs between board and schematic"}
    assert ("R3", True, False) in base_diffs and ("R10", True, False) in base_diffs, got["board_findings"]
    assert not [f for f in got["board_findings"] if f.get("variant") == "FabA" and f.get("reference") in ("R3", "R10")], got["board_findings"]


def test_board_disagreements_skips_unknown_dnp(root, monkeypatch):
    # (a) row["dnp"] is None when copy_as_kicad_reads refuses: no false DNP disagreement for R1.
    assert _confirm(root, [{"name": "FabA", "symbols": [{"reference": "R1", "dnp": True}]}])["ok"] is True

    def refuse(*_a):
        raise av.sheet_tree.SheetsNotWhole("a sheet climbs above the top folder")

    monkeypatch.setattr(av.sheet_tree, "copy_as_kicad_reads", refuse)
    got = av.list_assembly_variants(str(root))
    assert got["status"] == "incomplete", got
    assert not [f for f in got["board_findings"] if f.get("variant") == "FabA" and f.get("reference") == "R1"], got["board_findings"]

    # (b) Unlisted reference whose (variant, ref) is in sch_unknown: no "DNP differs in this variant on the board only".
    board = write_layer.load(root.with_suffix(".kicad_pcb"))
    fp = next(f for f in av._kids(board, "footprint") if any(p.get_string(1) == "R10" for p in av._kids(f, "property")))
    fp.children.append(parse_string('(variant (name "FabA") (dnp yes))'))
    findings = av._board_disagreements({"FabA": []}, board, {"R10": False}, sch_unknown={("FabA", "R10")})
    assert not [f for f in findings if f.get("variant") == "FabA" and f.get("reference") == "R10"], findings


