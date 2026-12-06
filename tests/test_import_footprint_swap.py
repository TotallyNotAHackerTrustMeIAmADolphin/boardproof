"""GitHub issue 348: the opt-in footprint swap of the schematic import (``replace_footprints``).

A symbol whose Footprint field names another library id than the board has gets the new library
footprint at the old raw (at ...) and side; reference, uuid, path and fields stay; pad nets come
from the kicad-cli netlist. Built on the rung-1 project (R1 is an R_0603 on the board)."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli, write_layer
from boardproof import schematic_import as si
from tests._fixture_copy import copy_fixture
from tests.test_schematic_import import NAME, RUNG1, _edit_sch, _first_revision, _kicad_cli_available, _symbol_with_ref

pytestmark = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")

R0805 = "Resistor_SMD:R_0805_2012Metric"


def _set_footprint(ref: str, lib_id: str):
    def edit(root) -> None:
        sym = _symbol_with_ref(root, ref)
        prop = next(p for p in sym.children if p.name == "property" and str(p.values[0]) == "Footprint")
        write_layer.set_string(prop, 1, lib_id)

    return edit


def _fp(pcb: Path, ref: str):
    found = [n for n in write_layer.load(pcb).children if n.name == "footprint" and si._reference_of(n) == ref]
    assert len(found) == 1
    return found[0]


def _raw(fp, name: str) -> list:
    nodes = [c for c in fp.children if not c.is_atom and c.name == name]  # the footprint's own, not a pad's
    assert len(nodes) <= 1, name
    return [str(v) for v in nodes[0].values] if nodes else None


@pytest.fixture()
def rev(tmp_path: Path) -> Path:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    return _first_revision(pcb, tmp_path) / pcb.name


def _swap(rev: Path, tmp_path: Path, **kw) -> tuple[dict, dict | None]:
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", **kw)
    if proposal["status"] != "proposed":
        return proposal, None
    return proposal, si.confirm_schematic_import(rev, proposal["revision_token"])


def test_the_swap_keeps_the_raw_position_side_uuid_and_path_and_nets_follow_the_netlist(rev: Path, tmp_path: Path) -> None:
    old = _fp(rev, "R1")
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["footprints_replaced"] == [
        {"reference": "R1", "board": "Resistor_SMD:R_0603_1608Metric", "schematic": R0805, "source": "installed"}
    ], proposal
    assert result["status"] == "imported", result
    new = _fp(tmp_path / "out2" / rev.name, "R1")
    assert str(new.values[0]) == R0805
    for token in ("at", "layer", "uuid", "path", "sheetname", "sheetfile"):
        assert _raw(new, token) == _raw(old, token), token
    assert all(str(p.values[1]) == R0805 for p in new.children if p.name == "property" and str(p.values[0]) == "Footprint")
    nets = si._pad_nets(write_layer.load(tmp_path / "out2" / rev.name))
    assert nets[("R1", "1")] == si._pad_nets(write_layer.load(rev))[("R1", "1")]
    # the 0805 pad is wider than the 0603 one: the library geometry is really in
    pad = next(p for p in new.children if p.name == "pad")
    assert float(pad.find("size").values[0]) != float(next(p for p in old.children if p.name == "pad").find("size").values[0])


def test_without_the_opt_in_nothing_is_swapped(rev: Path, tmp_path: Path) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal, result = _swap(rev, tmp_path)
    assert "footprints_replaced" not in proposal
    assert proposal["footprint_mismatches"][0]["reference"] == "R1"
    assert result["status"] == "imported", result
    assert str(_fp(tmp_path / "out2" / rev.name, "R1").values[0]) == "Resistor_SMD:R_0603_1608Metric"


def test_the_swap_is_in_the_plan_hash(rev: Path, tmp_path: Path) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    sch = rev.with_suffix(".kicad_sch")
    plain = si._plan(rev, sch, None, 5, 15.0, None, None)
    swapped = si._plan(rev, sch, None, 5, 15.0, None, None, replace_footprints=True)
    assert plain["plan_hash"] != swapped["plan_hash"]


def test_a_changed_swap_is_refused_at_confirm(rev: Path, tmp_path: Path, monkeypatch) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", replace_footprints=True)
    real = si._swap_plan
    monkeypatch.setattr(si, "_swap_plan", lambda *a, **k: [{**s, "file_sha256": "0"} for s in real(*a, **k)])
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] != "imported" and "changed since the proposal" in result["reason"], result
    assert not (tmp_path / "out2" / rev.name).exists()


def test_a_locked_footprint_is_refused_unless_the_flag_is_set(rev: Path, tmp_path: Path) -> None:
    root = write_layer.load(rev)
    fp = next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == "R1")
    fp.children.insert(2, write_layer.SExp.list("locked", write_layer.symbol("yes")))
    write_layer.save(root, rev)
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal, _ = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "blocked" and "R1" in proposal["reason"] and "locked" in proposal["reason"], proposal
    _, result = _swap(rev, tmp_path, replace_footprints=True, replace_locked=True)
    assert result["status"] == "imported", result
    assert _raw(_fp(tmp_path / "out2" / rev.name, "R1"), "locked") == ["yes"]


def test_a_new_copper_pad_with_no_netlist_node_is_refused(rev: Path, tmp_path: Path) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", "Package_TO_SOT_SMD:SOT-23"))
    before = rev.read_bytes()
    proposal, _ = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "blocked" and "R1: pad 3" in proposal["reason"], proposal
    assert rev.read_bytes() == before and not (tmp_path / "out2").exists()


def test_a_netlist_pin_with_no_pad_is_refused(rev: Path, tmp_path: Path) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", "TestPoint:TestPoint_Pad_D1.0mm"))
    proposal, _ = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "blocked" and "R1: netlist pin 2" in proposal["reason"], proposal


def test_a_new_courtyard_error_refuses_the_swap(rev: Path, tmp_path: Path) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", "Capacitor_THT:CP_Radial_D30.0mm_P10.00mm_SnapIn"))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "proposed", proposal
    assert result["status"] != "imported" and "new error-level DRC violation" in result["reason"], result
    assert not (tmp_path / "out2" / rev.name).exists()


def test_a_swap_that_is_not_written_is_refused(rev: Path, tmp_path: Path, monkeypatch) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", replace_footprints=True)
    monkeypatch.setattr(si, "_swap_footprint", lambda fp, spec, lib: None)
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] != "imported" and "R1" in result["reason"], result
    assert not (tmp_path / "out2" / rev.name).exists()


def test_an_unreadable_drc_refuses_the_swap(rev: Path, tmp_path: Path, monkeypatch) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", replace_footprints=True)

    def broken(*a, **k):
        raise RuntimeError("no report")

    monkeypatch.setattr(kicad_cli, "run_drc", broken)
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] != "imported" and not (tmp_path / "out2" / rev.name).exists(), result


# --- review of 348 at 64ca8b0: one test per guard -------------------------------------------------


def _edit_board(rev: Path, edit) -> None:
    root = write_layer.load(rev)
    edit(root, next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == "R1"))
    write_layer.save(root, rev)


def test_an_unresolved_library_id_is_refused(rev: Path, tmp_path: Path) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", "NoSuchLib:NoSuchFootprint"))
    proposal, _ = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "blocked" and "R1 (NoSuchLib:NoSuchFootprint)" in proposal["reason"], proposal


def test_a_reference_held_by_two_footprints_is_refused(rev: Path, tmp_path: Path) -> None:
    import copy

    def twin(root, fp) -> None:
        dup = copy.deepcopy(fp)
        write_layer.set_string(next(c for c in dup.children if not c.is_atom and c.name == "uuid"), 0, "00000000-0000-4000-8000-000000000348")
        root.children.insert(root.children.index(fp) + 1, dup)

    _edit_board(rev, twin)
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True)
    assert result is None and "R1: held by 2 footprints" in proposal["reason"], proposal


def test_a_back_side_footprint_is_refused(rev: Path, tmp_path: Path) -> None:
    _edit_board(rev, lambda root, fp: write_layer.set_string(next(c for c in fp.children if not c.is_atom and c.name == "layer"), 0, "B.Cu"))
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal, _ = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "blocked" and "R1: not on the front side" in proposal["reason"], proposal


def test_a_library_footprint_with_a_zone_is_refused(rev: Path, tmp_path: Path) -> None:
    # its zone is footprint-local in the library and board-absolute on a board: not moved, so refused
    _edit_sch(rev.parent, _set_footprint("R1", "Button_Switch_SMD:SW_SPST_GT-TC155X"))
    proposal, _ = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "blocked" and "library footprint has zone; swap not supported" in proposal["reason"], proposal


def test_a_netted_board_pad_the_library_lacks_is_refused(rev: Path, tmp_path: Path) -> None:
    # pads are read by number: board pad 3 (netted) has no pad in the 0805, so its connection would drop silently
    def renumber(root, fp) -> None:
        pad = next(p for p in fp.children if not p.is_atom and p.name == "pad" and str(p.values[0]) == "2")
        write_layer.set_string(pad, 0, "3")

    _edit_board(rev, renumber)
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal, _ = _swap(rev, tmp_path, replace_footprints=True)
    assert proposal["status"] == "blocked" and "R1: pad 3 on net" in proposal["reason"], proposal


def test_a_swap_that_changes_a_kept_token_is_refused(rev: Path, tmp_path: Path, monkeypatch) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", replace_footprints=True)
    real = si._swap_footprint

    def moved(fp, spec, lib) -> None:
        real(fp, spec, lib)
        fp.children.append(write_layer.SExp.list("locked", write_layer.symbol("yes")))

    monkeypatch.setattr(si, "_swap_footprint", moved)
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] != "imported" and "raw (locked ...) changed" in result["reason"], result
    assert not (tmp_path / "out2" / rev.name).exists()


def test_a_drc_report_without_schematic_parity_refuses_the_swap(rev: Path, tmp_path: Path, monkeypatch) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", replace_footprints=True)
    real = kicad_cli.run_drc

    def no_parity(*a, **k):
        assert k.get("schematic_parity"), "a swap runs DRC with --schematic-parity"
        report = real(*a, **k)
        report.pop("schematic_parity", None)
        return report

    monkeypatch.setattr(kicad_cli, "run_drc", no_parity)
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] != "imported" and "could not be read" in result["reason"], result
    assert not (tmp_path / "out2" / rev.name).exists()


# the keys main's plan hash had before issue 348 (c06a972): without the opt-in nothing may be added
MAIN_HASH_KEYS = {"netlist", "footprints", "unresolved", "stale_nets", "net_map", "symbol_fields", "fab_text",
                  "project_libs", "global_libs"}


def test_without_the_opt_in_the_plan_hash_has_mains_keys_only(rev: Path, monkeypatch) -> None:
    import hashlib
    import json

    seen: list[dict] = []
    real = json.dumps

    def spy(obj, *a, **k):
        if isinstance(obj, dict) and "netlist" in obj and "fab_text" in obj:
            seen.append(obj)
        return real(obj, *a, **k)

    monkeypatch.setattr(si.json, "dumps", spy)
    _edit_sch(rev.parent, _set_footprint("R1", R0805))
    sch = rev.with_suffix(".kicad_sch")
    digest = si._plan(rev, sch, None, 5, 15.0, None, None)["plan_hash"]
    assert len(seen) == 1 and set(seen[0]) == MAIN_HASH_KEYS, [sorted(s) for s in seen]
    assert digest == hashlib.sha256(real(seen[0], sort_keys=True).encode()).hexdigest()
