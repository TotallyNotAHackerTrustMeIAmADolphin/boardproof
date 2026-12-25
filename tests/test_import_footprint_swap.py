"""GitHub issue 348: the opt-in footprint swap of the schematic import (``replace_footprints``).

A symbol whose Footprint field names another library id than the board has gets the new library
footprint at the old raw (at ...) and side; reference, uuid and fields stay; pad nets come
from the kicad-cli netlist. Built on the rung-1 project (R1 is an R_0603 on the board)."""

from __future__ import annotations

import math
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
# sheet_links (issues 700 and 711): the sheet name, file and path are written on every import, without an option
MAIN_HASH_KEYS = {"sheet_links", "netlist", "footprints", "unresolved", "stale_nets", "net_map", "symbol_fields", "fab_text",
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


# --- issue 433: align -------------------------------------------------------------------------
HEADER = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"  # origin at pad 1; the 0603's is the body centre


def _pad1(pcb: Path, ref: str) -> tuple[float, float]:
    from boardproof import raw_geometry

    (fp,) = raw_geometry.read_footprints(write_layer.load(pcb), {ref})
    (pad,) = [p for p in fp.pads if p.number == "1"]
    return pad.at_mm


def _crtyd_centre(pcb: Path, ref: str) -> tuple[float, float]:
    from boardproof import raw_geometry

    fp = _fp(pcb, ref)
    x, y, a = raw_geometry.at_of(fp, "fp")
    return raw_geometry.place((x, y), a, si._anchor(fp, "courtyard"))


def _swapped_copy(rev: Path, tmp_path: Path, align: str) -> tuple[dict, Path]:
    """The proposal, and the swap applied by the confirm's own writer on a copy (the header may fail the DRC)."""
    import shutil

    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", replace_footprints=True, align=align)
    assert proposal["status"] == "proposed", proposal
    plan = si._plan(rev, rev.with_suffix(".kicad_sch"), None, 5, 10.0, None, None, replace_footprints=True, align=align)
    out = tmp_path / f"{align}.kicad_pcb"
    shutil.copy(rev, out)
    si._swap_all(out, plan["swaps"])
    return proposal, out


@pytest.mark.parametrize("align,anchor", [("pad1", _pad1), ("courtyard", _crtyd_centre)])
def test_align_keeps_the_anchor_where_it_was(rev: Path, tmp_path: Path, align, anchor) -> None:
    before = anchor(rev, "R1")
    _edit_sch(rev.parent, _set_footprint("R1", HEADER))
    proposal, out = _swapped_copy(rev, tmp_path, align)
    (row,) = proposal["footprints_replaced"]
    assert row["align"] == align and row["offset"] != [0.0, 0.0], row
    after = anchor(out, "R1")
    assert after == pytest.approx(before, abs=1e-5), (before, after)
    old_at = [float(v) for v in _raw(_fp(rev, "R1"), "at")]
    new_at = [float(v) for v in _raw(_fp(out, "R1"), "at")]
    assert new_at[0] - old_at[0] == pytest.approx(row["offset"][0]) and new_at[1] - old_at[1] == pytest.approx(row["offset"][1])
    assert new_at[2:] == old_at[2:]  # the orientation is kept


def test_align_origin_is_the_default_and_moves_pad_1(rev: Path, tmp_path: Path) -> None:
    before = _pad1(rev, "R1")
    _edit_sch(rev.parent, _set_footprint("R1", HEADER))
    proposal, out = _swapped_copy(rev, tmp_path, "origin")
    assert "offset" not in proposal["footprints_replaced"][0]
    assert _raw(_fp(out, "R1"), "at") == _raw(_fp(rev, "R1"), "at")
    assert _pad1(out, "R1") != pytest.approx(before, abs=1e-3)


# The 0603's pad 1 sits at (-0.825, 0) in its own frame, the header's at its origin, so the header's (at) must
# land on the old pad 1: (at) + (lx cos a + ly sin a, -lx sin a + ly cos a), worked out by hand (y points down).
@pytest.mark.parametrize("angle,move", [(0, (-0.825, 0.0)), (90, (0.0, 0.825)), (30, (-0.714471, 0.4125))])
def test_align_is_applied_on_a_rotated_footprint(rev: Path, tmp_path: Path, angle, move) -> None:
    root = write_layer.load(rev)
    fp = next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == "R1")
    write_layer.set_number(fp.find("at"), 2, angle)  # pads keep their stored angle: only the footprint frame turns
    write_layer.save(root, rev)
    x, y = (float(v) for v in _raw(_fp(rev, "R1"), "at")[:2])
    _edit_sch(rev.parent, _set_footprint("R1", HEADER))
    proposal, out = _swapped_copy(rev, tmp_path, "pad1")
    assert proposal["footprints_replaced"][0]["offset"] == pytest.approx(list(move), abs=1e-6)
    assert [float(v) for v in _raw(_fp(out, "R1"), "at")[:2]] == pytest.approx([x + move[0], y + move[1]], abs=1e-6)


def test_an_npth_numbered_1_is_no_pad_1() -> None:
    lib = write_layer.load(si.Resolver(Path("."), None).resolve(HEADER)[0])
    pad1 = next(p for p in lib.children if p.name == "pad" and str(p.values[0]) == "1")
    write_layer.set_symbol(pad1, 1, "np_thru_hole")
    with pytest.raises(si.RawGeometryError, match="0 copper pads numbered 1"):
        si._anchor(lib, "pad1")


def test_a_part_without_pad_1_blocks_align_pad1(rev: Path, tmp_path: Path) -> None:
    _edit_sch(rev.parent, _set_footprint("R1", "MountingHole:MountingHole_3.2mm_M3"))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "o", replace_footprints=True, align="pad1")
    assert proposal["status"] == "blocked" and "R1: align=pad1: 0 copper pads numbered 1" in proposal["reason"], proposal


def test_a_footprint_without_courtyard_has_no_courtyard_anchor() -> None:
    lib = write_layer.load(si.Resolver(Path("."), None).resolve(HEADER)[0])
    lib.children[:] = [c for c in lib.children if c.is_atom or c.find("layer") is None
                       or str(c.find("layer").values[0]) != "F.CrtYd"]
    with pytest.raises(si.RawGeometryError, match="no courtyard"):
        si._anchor(lib, "courtyard")


def test_align_needs_replace_footprints_and_a_known_mode(rev: Path, tmp_path: Path) -> None:
    assert si.propose_schematic_import(rev, align="pad1")["reason"] == "align needs replace_footprints=true"
    assert "align must be" in si.propose_schematic_import(rev, replace_footprints=True, align="x")["reason"]


def test_the_confirm_replans_with_align_and_writes_the_aligned_position(rev: Path, tmp_path: Path) -> None:
    before = _pad1(rev, "R1")
    _edit_sch(rev.parent, _set_footprint("R1", HEADER))
    proposal, result = _swap(rev, tmp_path, replace_footprints=True, align="pad1")
    assert proposal["status"] == "proposed", proposal
    assert "changed since the proposal" not in str(result.get("reason")), result  # align is in the token and the plan hash
    assert result["status"] == "imported", result
    assert _pad1(tmp_path / "out2" / rev.name, "R1") == pytest.approx(before, abs=1e-5)


def test_conflicting_copper_is_found_at_the_aligned_pads(rev: Path, tmp_path: Path) -> None:
    """Issue 433 item 5: a via on the aligned new pad 2 is listed; with the origin kept it is clear of every pad."""
    from boardproof import raw_geometry
    from tests.test_import_conflicting_copper import _node

    _edit_sch(rev.parent, _set_footprint("R1", HEADER))
    _, out = _swapped_copy(rev, tmp_path, "pad1")
    (fp,) = raw_geometry.read_footprints(write_layer.load(out), {"R1"})
    x, y = next(p for p in fp.pads if p.number == "2").at_mm
    (row,) = si._plan(rev, rev.with_suffix(".kicad_sch"), None, 5, 10.0, None, None, replace_footprints=True, align="pad1")["swaps"]
    dx, dy = row["offset"]
    k = 0.8 / math.hypot(dx, dy)  # inside the aligned 1.7 mm pad, on its side away from the unaligned one
    x, y = x + dx * k, y + dy * k
    uid = "aaaaaaaa-0433-4000-8000-000000000001"
    root = write_layer.load(rev)
    root.children.append(_node("via", _node("at", x, y), _node("size", 0.3), _node("drill", 0.2),
                               _node("layers", write_layer.string("F.Cu"), write_layer.string("B.Cu")),
                               _node("net", 0), _node("uuid", write_layer.string(uid))))
    write_layer.save(root, rev)
    sch = rev.with_suffix(".kicad_sch")
    origin = si._plan(rev, sch, None, 5, 10.0, None, None, replace_footprints=True)
    aligned = si._plan(rev, sch, None, 5, 10.0, None, None, replace_footprints=True, align="pad1")
    assert si._conflicting_copper(rev, origin["swaps"]) == []
    assert [c["uuid"] for c in si._conflicting_copper(rev, aligned["swaps"])] == [uid]
